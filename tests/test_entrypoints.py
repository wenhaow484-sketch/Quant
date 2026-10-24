"""CLI 从其它工作目录运行，并验证默认预览不会产生数据输出。"""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import hashlib

from audit_sources import verify_manifest, verify_copies

from quant_core.config import PROJECT_ROOT


class EntrypointTests(unittest.TestCase):
    def test_archived_copies_can_be_checked_without_original_source_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy = root / "backup/original.txt"
            copy.parent.mkdir()
            copy.write_text("original", encoding="utf-8")
            manifest = root / "copies.json"
            row = {"source": str(root / "no-longer-present.txt"), "copy": "backup/original.txt", "sha256": hashlib.sha256(copy.read_bytes()).hexdigest()}
            manifest.write_text(json.dumps({"copies": [row]}), encoding="utf-8")
            self.assertEqual(verify_copies(manifest, root)["problems"], [])
            copy.write_text("damaged", encoding="utf-8")
            self.assertEqual(verify_copies(manifest, root)["problems"][0]["problem"], "content_changed")

    def test_integrity_manifest_preserves_nanosecond_precision(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "original.txt"
            path.write_text("original", encoding="utf-8")
            manifest = Path(tmp) / "manifest.json"
            row = {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "mtime_ns": str(path.stat().st_mtime_ns)}
            manifest.write_text(json.dumps({"files": [row]}), encoding="utf-8")
            self.assertEqual(verify_manifest(manifest)["problems"], [])
            path.write_text("changed", encoding="utf-8")
            self.assertEqual(verify_manifest(manifest)["problems"][0]["problem"], "content_changed")

    def test_conversion_cli_is_dry_run_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "raw/qmt/600000_SH_2025.csv"
            raw.parent.mkdir(parents=True)
            raw.write_text("stock_code,trade_time,open,high,low,close,volume,amount\n600000.SH,20250102,10,11,9,10.5,100,105000\n", encoding="utf-8")
            environment = dict(os.environ, QUANT_DATA_ROOT=str(root))
            environment.pop("QUANT_CONFIG", None)
            result = subprocess.run([sys.executable, "-X", "utf8", str(PROJECT_ROOT / "scripts/csv_to_parquet.py")], cwd=root, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('"dry_run"', result.stdout)
            self.assertFalse((root / "parquet").exists())

    def test_notebooks_compile_and_have_no_saved_outputs(self):
        for path in (PROJECT_ROOT / "research/xgb_stock_selection/notebooks").glob("*.ipynb"):
            notebook = json.loads(path.read_text(encoding="utf-8"))
            for index, cell in enumerate(notebook["cells"]):
                if cell["cell_type"] == "code":
                    compile("".join(cell["source"]), f"{path.name}:{index}", "exec")
                    self.assertEqual(cell.get("outputs", []), [])

    def test_qmt_default_does_not_require_sdk(self):
        result = subprocess.run([sys.executable, "-X", "utf8", str(PROJECT_ROOT / "scripts/qmt_data.py")], capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("未调用 API", result.stdout)
