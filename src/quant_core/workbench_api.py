"""工作台后端只读服务层（Workbench Read-Only API）。

统一收口所有面向 `ui/` 的受限内存 DuckDB 查询、异常类型暴露与健康度汇总，
使 `ui/` 完全解耦 `duckdb` 直连，并强制所有页面查询受限于 384MB 内存与禁用扩展沙箱。
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

from .capacity_portfolio import latest_capacity_study
from .catalog_registry import build_master_registry
from .config import Settings, load_settings
from .data_api import READ_DUCKDB_CONFIG
from .financial_canonical import latest_release as latest_financial_v10

DuckDBError = duckdb.Error
DuckDBIOError = duckdb.IOException


@contextmanager
def readonly_connection(
    config: dict[str, str | bool | int | float | list[str]] | None = None,
) -> Iterator[duckdb.DuckDBPyConnection]:
    """创建受限内存、禁自动加载扩展的内存 DuckDB 只读连接。"""
    effective = READ_DUCKDB_CONFIG if config is None else config
    with duckdb.connect(config=effective) as con:
        yield con


def query_parquet(
    path: Path | str,
    select: str = "*",
    where: str = "",
    params: Sequence[Any] = (),
    order: str = "",
) -> pd.DataFrame:
    """在受限只读内存连接上对单个已验 Parquet 执行参数化查询。"""
    with readonly_connection() as con:
        return con.execute(
            "SELECT " + select + " FROM read_parquet(?) " + where + " " + order,
            [str(path), *params],
        ).df()


def query_sql(sql: str, params: Sequence[Any] = ()) -> pd.DataFrame:
    """在受限只读内存连接上执行参数化 SQL 并返回 DataFrame。"""
    with readonly_connection() as con:
        return con.execute(sql, list(params)).df()


def query_rows(sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
    """在受限只读内存连接上执行参数化 SQL 并返回行元组列表。"""
    with readonly_connection() as con:
        return con.execute(sql, list(params)).fetchall()


def workspace_health_summary(settings: Settings | None = None) -> dict[str, Any]:
    """返回「今日决策 / 数据与运维」首页所需的只读健康度总览。"""
    resolved = load_settings() if settings is None else settings
    registry = build_master_registry(resolved)
    study = latest_capacity_study(resolved)
    v10 = latest_financial_v10(resolved)
    return {
        "registry": registry,
        "financial_canonical_v10": {
            "materialized": v10 is not None,
            "month_count": len(v10["months"]) if v10 else 0,
        },
        "has_capacity_study": study is not None,
        "capacity_window": study.get("window") if study else None,
        "capacity_generated_at": study.get("generated_at") if study else None,
    }
