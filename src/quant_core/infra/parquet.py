"""DuckDB-backed immutable Parquet IO."""

from pathlib import Path
import os
import uuid
import pandas as pd
import duckdb
from tempfile import NamedTemporaryFile
from .artifacts import file_reference
from .hashing import sha256
from .database import READ_DUCKDB_CONFIG, memory_database


def quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def parquet_new(frame, path):
    path = Path(path)
    if path.exists():
        raise FileExistsError("拒绝覆盖 Parquet")
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(".partial-" + uuid.uuid4().hex + ".parquet")
    try:
        with memory_database() as con:
            con.register("input_frame", frame)
            con.execute("COPY input_frame TO " + quote(partial) + " (FORMAT PARQUET, COMPRESSION ZSTD)")
        # Windows rename 在目标已存在时失败；其他平台用排他硬链接发布。
        if os.name == "nt":
            os.rename(partial, path)
        else:
            os.link(partial, path)
            partial.unlink()
    finally:
        partial.unlink(missing_ok=True)
    with memory_database() as con:
        rows = con.execute("SELECT count(*) FROM read_parquet(?)", [str(path)]).fetchone()[0]
    if rows != len(frame):
        raise ValueError("Parquet 读回行数不一致")
    return {"rows": rows, "sha256": sha256(path)}


def read_pinned_parquet(
    path: Path | str,
    *,
    columns: list[str] | tuple[str, ...] | None = None,
) -> pd.DataFrame:
    """以受限内存的 DuckDB 只读读取已验哈希 Parquet，供 UI 与研究复用（零 PyArrow 依赖）。"""
    projection = "*" if columns is None else ",".join('"' + str(c).replace('"', '""') + '"' for c in columns)
    with duckdb.connect(config=READ_DUCKDB_CONFIG) as con:
        return con.execute(
            f"SELECT {projection} FROM read_parquet(?, hive_partitioning=false)",
            [str(path)],
        ).df()


def save_partition(settings, frame, path):
    if path.exists():
        with NamedTemporaryFile(suffix=".parquet", dir=path.parent, delete=False) as tmp:
            comparison = Path(tmp.name)
        comparison.unlink()
        try:
            parquet_new(frame, comparison)
            if sha256(comparison) != sha256(path):
                raise ValueError("market_partition_orphan_mismatch")
        finally:
            comparison.unlink(missing_ok=True)
    else:
        parquet_new(frame, path)
    return file_reference(settings, path)
