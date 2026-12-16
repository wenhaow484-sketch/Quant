"""Warehouse-relative references, validation and immutable local files."""

from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
import json
import os
import re
import uuid

from .config import within_root
from .hashing import fingerprint, sha256


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def file_reference(settings, path):
    path = Path(path).resolve()
    if not path.is_relative_to(settings.warehouse):
        raise ValueError("来源越出warehouse")
    return {"path": path.relative_to(settings.warehouse).as_posix(), "sha256": sha256(path)}


def exact_keys(value, expected, name):
    if not isinstance(value, dict) or set(value) != set(expected):
        raise ValueError(f"{name}字段缺失或未知；不允许静默默认")


def checked_reference(value):
    exact_keys(value, ("path", "sha256"), "冻结引用")
    path, digest = value["path"], value["sha256"]
    if (
        not isinstance(path, str)
        or not path
        or "\\" in path
        or ":" in path
        or PurePosixPath(path).is_absolute()
        or ".." in PurePosixPath(path).parts
        or not isinstance(digest, str)
        or not re.fullmatch("[0-9a-f]{64}", digest)
    ):
        raise ValueError("冻结引用必须为数据仓库内相对路径及明确SHA-256")


def json_new(path, value, *, before_publish=None):
    path = Path(path)
    if path.exists():
        raise FileExistsError("拒绝覆盖 JSON")
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(".partial-" + uuid.uuid4().hex + ".json")
    try:
        with partial.open("x", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        # 与Parquet相同：同目录完整写入后排他发布，中断不留下可见的半份清单。
        if before_publish is not None:
            before_publish()
        if os.name == "nt":
            os.rename(partial, path)
        else:
            os.link(partial, path)
    finally:
        partial.unlink(missing_ok=True)


def immutable_report(settings, prefix, value):
    path = settings.reports / (prefix + "_" + fingerprint(value) + ".json")
    if path.exists():
        if json.loads(path.read_text(encoding="utf-8")) != value:
            raise ValueError("内容指纹冲突")
    else:
        json_new(path, value)
    return path


def read_json_reference(settings, reference):
    path = within_root(settings.warehouse, reference["path"])
    if sha256(path) != reference["sha256"]:
        raise ValueError("来源JSON哈希不符")
    return json.loads(path.read_text(encoding="utf-8"))
