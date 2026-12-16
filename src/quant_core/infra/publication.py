"""Immutable publication documents and hash-checked readers."""

from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .artifacts import checked_reference, file_reference
from .hashing import sha256
from .config import within_root


def write_object(settings, folder, value):
    folder.mkdir(parents=True, exist_ok=True)
    contents = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf8")
    digest = hashlib.sha256(contents).hexdigest()
    path = folder / (digest + ".json")
    if not path.exists():
        with NamedTemporaryFile(dir=folder, delete=False) as f:
            f.write(contents)
            f.flush()
            os.fsync(f.fileno())
        try:
            try:
                if os.name == "nt":
                    os.rename(f.name, path)
                else:
                    os.link(f.name, path)
            except FileExistsError:
                pass  # Identical concurrent publications are checked below.
        finally:
            Path(f.name).unlink(missing_ok=True)
    if sha256(path) != digest:
        raise ValueError("market_immutable_object_hash_mismatch")
    return file_reference(settings, path)


def update_pointer(path, value):
    """Caller holds the domain publication lock for read-modify-write sequences."""
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf8", delete=False) as f:
        try:
            json.dump(value, f)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            Path(f.name).unlink(missing_ok=True)
            raise
    try:
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


class FrozenReader:
    def __init__(self, settings):
        self.settings = settings
        self.inputs = {}
        self.read_rows = 0

    def file(self, ref, *, data_root=False):
        root = self.settings.data_root if data_root else self.settings.warehouse
        path = within_root(root, ref["path"])
        known = self.inputs.get(path)
        if known and known["sha256"] != ref["sha256"]:
            raise ValueError(f"同路径冻结引用冲突 {path.name}")
        if not known:
            if sha256(path) != ref["sha256"]:
                raise ValueError(f"冻结文件哈希不符 {path.name}")
            self.inputs[path] = dict(
                path=path.relative_to(root).as_posix(),
                sha256=ref["sha256"],
                root="data_root" if data_root else "warehouse",
            )
        return path

    def json(self, ref):
        return json.loads(self.file(ref).read_text(encoding="utf-8"))

    def calendar(self, ref):
        if ref.get("kind") == "legacy":
            self.file(ref, data_root=True)
            self.file(dict(path=ref["manifest"], sha256=ref["manifest_sha256"]), data_root=True)
        else:
            raw = ref["record"]
            meta = self.json(dict(path=raw["manifest_path"], sha256=raw["manifest_sha256"]))
            self.file(dict(path=meta["parquet_path"], sha256=meta["parquet_sha256"]))

    def partition(self, base, table):
        manifest = self.json(base["manifest"])
        rows = [r for r in manifest["files"] if r["table"] == table]
        if len(rows) != 1 or manifest.get("research_ready") is not False:
            raise ValueError(f"冻结Core缺表、冲突或准入不符 {table}")
        part = rows[0]
        path = within_root(within_root(self.settings.warehouse, base["root"]), part["path"])
        return self.file(
            dict(path=path.relative_to(self.settings.warehouse).as_posix(), sha256=part["sha256"])
        )

    def confirm_unchanged(self):
        for path, ref in self.inputs.items():
            if sha256(path) != ref["sha256"]:
                raise ValueError(f"运行期间输入发生变化 {path.name}")


@lru_cache(maxsize=16384)
def _file_digest(path, signature):
    return sha256(path)


class PublicationReader(FrozenReader):
    """Recheck signatures on every read; cache is content-version aware, not path-only."""

    def file(self, ref, *, data_root=False):
        checked_reference({k: ref[k] for k in ("path", "sha256")})
        root = self.settings.data_root if data_root else self.settings.warehouse
        path = within_root(root, ref["path"])
        previous = self.inputs.get(path)
        if previous and previous["sha256"] != ref["sha256"]:
            raise ValueError("同路径冻结引用冲突")

        def signature():
            stat = path.stat()
            return stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino

        before = signature()
        if _file_digest(path, before) != ref["sha256"] or before != signature():
            raise ValueError("冻结文件哈希不符：" + path.name)
        self.inputs[path] = dict(
            path=ref["path"], sha256=ref["sha256"], root="data_root" if data_root else "warehouse"
        )
        return path
