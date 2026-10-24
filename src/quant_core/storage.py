"""生产 DuckDB 只读；Parquet 仅发布到尚不存在的新文件。"""

from contextlib import contextmanager
import os
from pathlib import Path
import tempfile

import duckdb
import pandas as pd


@contextmanager
def connect_readonly(path: Path):
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"数据库不存在，拒绝隐式创建: {path}")
    con = duckdb.connect(str(path), read_only=True)
    try:
        yield con
    finally:
        con.close()


def inspect_database(path: Path) -> list[dict]:
    with connect_readonly(path) as con:
        objects = con.execute("SELECT table_schema, table_name, table_type FROM information_schema.tables WHERE table_schema NOT IN ('information_schema', 'pg_catalog') ORDER BY table_schema, table_name").fetchall()
        result = []
        for schema, name, kind in objects:
            identifier = '"' + schema.replace('"', '""') + '"."' + name.replace('"', '""') + '"'
            # 默认只取元数据，避免在未来的大表上无意执行全表计数。
            columns = con.execute("DESCRIBE " + identifier).fetchall()
            result.append({"schema": schema, "name": name, "kind": kind, "columns": [(c[0], c[1]) for c in columns]})
        return result


def read_parquet(path: Path) -> pd.DataFrame:
    with duckdb.connect(":memory:") as con:
        return con.execute("SELECT * FROM read_parquet(?)", [str(path)]).df()


def preview_daily(folder: Path, limit: int = 10) -> pd.DataFrame:
    if not 1 <= limit <= 1000:
        raise ValueError("limit 必须在 1 到 1000 之间")
    paths = sorted(str(p) for p in Path(folder).glob("*.parquet"))
    if not paths:
        raise FileNotFoundError(f"没有 Parquet: {folder}")
    with duckdb.connect(":memory:") as con:
        con.read_parquet(paths).create_view("prices_daily")
        return con.execute("SELECT stock_code, trade_date, close, volume FROM prices_daily ORDER BY trade_date DESC, stock_code LIMIT ?", [limit]).df()


def write_parquet_new(frame: pd.DataFrame, destination: Path) -> Path:
    destination = Path(destination)
    if destination.suffix.lower() != ".parquet":
        raise ValueError("输出扩展名必须是 .parquet")
    if destination.exists():
        raise FileExistsError(f"拒绝覆盖已有文件: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".quant-", suffix=".parquet", dir=destination.parent)
    os.close(fd)
    temporary = Path(name)
    try:
        with duckdb.connect(":memory:") as con:
            con.register("source_frame", frame)
            con.execute("COPY source_frame TO ? (FORMAT PARQUET)", [str(temporary)])
        # Windows rename 在目标存在时失败，且同目录发布不暴露半写文件。
        # POSIX rename 会覆盖，因此其它系统改用拒绝覆盖的硬链接。
        if os.name == "nt":
            os.rename(temporary, destination)
        else:
            os.link(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination
