"""合成凭据及临时路径边界检查，不访问网络或真实数据目录。"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core.codec import decode_frame, encode_frame, pack, unpack
from quant_core.config import PROJECT_ROOT, load_settings


@contextmanager
def resolved_link(link, target):
    """模拟OS解析已有链接的结果；测试环境无需创建junction的系统权限。"""
    original = Path.resolve

    def resolve(path, *args, **kwargs):
        try:
            tail = path.absolute().relative_to(link)
        except ValueError:
            return original(path, *args, **kwargs)
        return original(target / tail, *args, **kwargs)

    with patch.object(Path, "resolve", resolve):
        yield


class SecurityTests(unittest.TestCase):
    def setUp(self):
        scratch = PROJECT_ROOT / ".tmp" / "tests_v2"
        scratch.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="security-", dir=scratch)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.data = self.root / "data"
        self.warehouse = self.data / "warehouse_v1"
        self.warehouse.mkdir(parents=True)
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.config = self.root / "settings.toml"
        self.config.write_text("[paths]\ndata_root = " + json.dumps(self.data.as_posix()) + "\n", encoding="utf-8")
        clean = {k:v for k,v in os.environ.items() if k not in {"QUANT_CONFIG", "QUANT_DATA_ROOT", "PANDA_DATA_BASE_URL"}}
        environment = patch.dict(os.environ, clean, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def test_utf8_secret_redacted_in_nested_raw_bytes_and_index(self):
        secret = "synthetic-口令"
        original = pd.DataFrame({"blob": [b"before:" + secret.encode("utf-8")],
                                 "nested": [{"ordinary": [secret.encode("utf-8"), b"kept"]}]},
                                index=pd.Index([secret.encode("utf-8")], name="row"))
        stored, meta = encode_frame(original, secrets=(secret,))
        restored = decode_frame(stored, meta)
        self.assertEqual(restored.blob.iloc[0], b"before:[REDACTED]")
        self.assertEqual(restored.nested.iloc[0], {"ordinary": [b"[REDACTED]", b"kept"]})
        self.assertEqual(restored.index[0], b"[REDACTED]")
        self.assertNotIn(secret, "\n".join(stored["__raw_payload"]))

    def test_raw_byte_secrets_and_overlaps_preserve_other_binary_values(self):
        raw_secret = b"\xffsynthetic\x00"
        value = b"left:" + raw_secret + b":synthetic-token-long:right"
        encoded = pack(value, secrets=(raw_secret, "synthetic-token", "synthetic-token-long"))
        self.assertEqual(unpack(encoded), b"left:[REDACTED]:[REDACTED]:right")
        self.assertEqual(unpack(pack(b"\x00\xffordinary", (raw_secret,))), b"\x00\xffordinary")
        self.assertEqual(pack("echo:synthetic-token", (b"synthetic-token",)), "echo:[REDACTED]")

    def test_every_warehouse_child_rejects_resolved_link_escape(self):
        for name in ("raw", "core", "mart", "state", "reports", "catalog.duckdb"):
            with self.subTest(name=name), resolved_link(self.warehouse / name, self.outside):
                with self.assertRaisesRegex(ValueError, "越界"):
                    load_settings(self.config)
        self.assertEqual(list(self.outside.iterdir()), [])

    def test_normal_paths_work_but_layer_cannot_alias_warehouse_root(self):
        settings = load_settings(self.config)
        self.assertEqual(settings.raw, self.warehouse / "raw")
        self.assertEqual(settings.catalog, self.warehouse / "catalog.duckdb")
        with resolved_link(self.warehouse / "raw", self.warehouse):
            with self.assertRaisesRegex(ValueError, "根目录"):
                load_settings(self.config)


if __name__ == "__main__":
    unittest.main()
