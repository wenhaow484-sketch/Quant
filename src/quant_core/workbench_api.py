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
from .opening_auction import KIND as AUCTION_KIND, catalog as auction_catalog

DuckDBError = duckdb.Error
DuckDBIOError = duckdb.IOException
_AUCTION_SUMMARY_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}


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


def auction_verification_summary(settings: Settings | None = None) -> dict[str, Any]:
    """只读汇总开盘集合竞价全库核准分布（成交 / 零成交 / 待核 / 停牌不可得）。

    按目录库文件 `(resolved_path, mtime_ns, size)` 做进程内缓存，避免页面交互重跑全量扫描；
    只要底层 DuckDB 有任何更新，缓存即自动失效。
    """
    resolved = load_settings() if settings is None else settings
    db_file = resolved.state / (AUCTION_KIND + ".duckdb")
    if not db_file.is_file():
        return {"available": False, "rows": [], "totals": {}}
    stat = db_file.stat()
    cache_key = (str(db_file.resolve()), int(stat.st_mtime_ns), int(stat.st_size))
    cached = _AUCTION_SUMMARY_CACHE.get(cache_key)
    if cached is not None:
        return {
            "available": cached["available"],
            "rows": [dict(item) for item in cached["rows"]],
            "totals": dict(cached["totals"]),
        }
    with auction_catalog(resolved, read_only=True) as db:
        has_public = bool(
            db.execute("SELECT 1 FROM duckdb_views() WHERE view_name='opening_auction_daily'").fetchone()
        )
        if not has_public:
            return {"available": False, "rows": [], "totals": {}}
        cols = [row[0] for row in db.execute("DESCRIBE opening_auction_daily").fetchall()]
        v_expr = (
            "verification_status"
            if "verification_status" in cols
            else "CASE WHEN status IN ('traded', 'no_trade') THEN 'verified' ELSE 'unavailable' END"
        )
        raw = db.execute(
            f"""SELECT {v_expr} AS v_status,
                       status,
                       COUNT(*) AS n,
                       CAST(MIN(trade_date) AS VARCHAR) AS first_day,
                       CAST(MAX(trade_date) AS VARCHAR) AS last_day,
                       COUNT(DISTINCT trade_date) AS n_days,
                       GROUPING({v_expr}, status) AS grp_mask
                FROM opening_auction_daily
                GROUP BY GROUPING SETS (({v_expr}, status), ())
                ORDER BY grp_mask, v_status, status"""
        ).fetchall()
    rows: list[dict[str, Any]] = []
    total_days = 0
    for v, st, n, first_d, last_d, n_days, grp_mask in raw:
        if int(grp_mask) != 0:
            total_days = int(n_days or 0)
            continue
        rows.append(
            {
                "verification_status": str(v),
                "status": str(st),
                "count": int(n),
                "first_day": str(first_d),
                "last_day": str(last_d),
            }
        )
    totals = {
        "days": total_days,
        "verified_traded": sum(int(r["count"]) for r in rows if r["verification_status"] == "verified" and r["status"] == "traded"),
        "verified_no_trade": sum(int(r["count"]) for r in rows if r["verification_status"] == "verified" and r["status"] == "no_trade"),
        "screen_unverified": sum(int(r["count"]) for r in rows if r["verification_status"] == "screen_unverified"),
        "unavailable": sum(int(r["count"]) for r in rows if r["verification_status"] == "unavailable"),
        "total_rows": sum(int(r["count"]) for r in rows),
    }
    result: dict[str, Any] = {"available": True, "rows": rows, "totals": totals}
    _AUCTION_SUMMARY_CACHE[cache_key] = {
        "available": True,
        "rows": [dict(item) for item in rows],
        "totals": dict(totals),
    }
    return result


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
