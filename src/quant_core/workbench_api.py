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

from .capacity_portfolio import STUDY_KIND as CAPACITY_STUDY_KIND, latest_capacity_study
from .catalog_registry import DOMAIN_DBS
from .infra.database import catalog_connection
from .infra.publication import PublicationReader
from concurrent.futures import ThreadPoolExecutor
from .config import PROJECT_ROOT, Settings, load_settings
from .data_api import READ_DUCKDB_CONFIG
from .financial_canonical import latest_release as latest_financial_v10
from .opening_auction import KIND as AUCTION_KIND, catalog as auction_catalog, releases as _auction_releases

DuckDBError = duckdb.Error
DuckDBIOError = duckdb.IOException
_AUCTION_SUMMARY_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}
_AUCTION_PARTITION_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}
_AUCTION_MONTHLY_CACHE: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
_AUCTION_DAYS_CACHE: dict[tuple[Any, ...], list[str]] = {}
_HEALTH_SUMMARY_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}


def _file_sig(path: Path) -> tuple[int, ...] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size, st.st_ctime_ns, st.st_ino)
    except OSError:
        return None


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
    cache_key = (str(db_file.resolve()), _file_sig(db_file), _file_sig(Path(str(db_file)+".wal")))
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


def auction_partition_summary(settings: Settings | None = None) -> dict[str, Any]:
    """极速只读汇总开盘集合竞价元数据表 `auction_partitions`（~90 ms 冷读 / < 0.1 ms 缓存命中）。

    用于首屏 KPI 快速展示，避免每次打开「数据与运维」时全量扫描 1,674 个 Parquet 分区。
    若合成测试库仅建了 `opening_auction_daily` 视图而无 `auction_partitions` 表，则自动回退全表汇总。
    """
    resolved = load_settings() if settings is None else settings
    db_file = resolved.state / (AUCTION_KIND + ".duckdb")
    if not db_file.is_file():
        return {"available": False, "totals": {}}
    cache_key = (str(db_file.resolve()), _file_sig(db_file), _file_sig(Path(str(db_file)+".wal")))
    cached = _AUCTION_PARTITION_CACHE.get(cache_key)
    if cached is not None:
        return {"available": cached["available"], "totals": dict(cached["totals"])}

    with auction_catalog(resolved, read_only=True) as db:
        has_parts = bool(
            db.execute("SELECT 1 FROM duckdb_tables() WHERE table_name='auction_partitions'").fetchone()
        )
        if not has_parts:
            full = auction_verification_summary(resolved)
            totals_fallback = dict(full.get("totals") or {})
            if full.get("available"):
                rows = full.get("rows") or []
                totals_fallback.setdefault("first_day", min((r["first_day"] for r in rows), default="—"))
                totals_fallback.setdefault("last_day", max((r["last_day"] for r in rows), default="—"))
                totals_fallback.setdefault(
                    "flagged",
                    int(totals_fallback.get("screen_unverified", 0)) + int(totals_fallback.get("unavailable", 0)),
                )
            return {"available": bool(full.get("available")), "totals": totals_fallback}
        row = db.execute(
            """SELECT COUNT(*),
                      CAST(MIN(trade_date) AS VARCHAR),
                      CAST(MAX(trade_date) AS VARCHAR),
                      COALESCE(SUM(expected), 0),
                      COALESCE(SUM(traded), 0),
                      COALESCE(SUM(no_trade), 0),
                      COALESCE(SUM(flagged), 0)
               FROM auction_partitions"""
        ).fetchone()
    if row is None or int(row[0] or 0) == 0:
        return {"available": False, "totals": {}}
    totals: dict[str, Any] = {
        "days": int(row[0]),
        "first_day": str(row[1]),
        "last_day": str(row[2]),
        "total_rows": int(row[3]),
        "verified_traded": int(row[4]),
        "verified_no_trade": int(row[5]),
        "flagged": int(row[6]),
    }
    _AUCTION_PARTITION_CACHE[cache_key] = {"available": True, "totals": dict(totals)}
    return {"available": True, "totals": totals}


def auction_monthly_series(settings: Settings | None = None) -> list[dict[str, Any]]:
    """按自然月聚合 `auction_partitions` 元数据（~50 ms 冷读 / < 1 ms 缓存命中），供动态趋势图渲染。"""
    resolved = load_settings() if settings is None else settings
    db_file = resolved.state / (AUCTION_KIND + ".duckdb")
    if not db_file.is_file():
        return []
    cache_key = (str(db_file.resolve()), _file_sig(db_file), _file_sig(Path(str(db_file)+".wal")))
    cached = _AUCTION_MONTHLY_CACHE.get(cache_key)
    if cached is not None:
        return [dict(item) for item in cached]

    with auction_catalog(resolved, read_only=True) as db:
        has_parts = bool(
            db.execute("SELECT 1 FROM duckdb_tables() WHERE table_name='auction_partitions'").fetchone()
        )
        if not has_parts:
            return []
        raw = db.execute(
            """SELECT strftime(trade_date, '%Y-%m') AS ym,
                      COUNT(*) AS days,
                      COALESCE(SUM(traded), 0) AS verified_traded,
                      COALESCE(SUM(no_trade), 0) AS verified_no_trade,
                      COALESCE(SUM(flagged), 0) AS flagged,
                      COALESCE(SUM(expected), 0) AS total_rows
               FROM auction_partitions
               GROUP BY 1
               ORDER BY 1"""
        ).fetchall()

    rows: list[dict[str, Any]] = []
    for ym, days, traded, no_trade, flagged, total_rows in raw:
        v_traded = int(traded or 0)
        v_no_trade = int(no_trade or 0)
        n_flagged = int(flagged or 0)
        n_total = int(total_rows or (v_traded + v_no_trade + n_flagged))
        v_ratio = (v_traded + v_no_trade) / n_total if n_total > 0 else 0.0
        rows.append(
            {
                "month": str(ym),
                "days": int(days or 0),
                "verified_traded": v_traded,
                "verified_no_trade": v_no_trade,
                "flagged": n_flagged,
                "total_rows": n_total,
                "verified_ratio": round(v_ratio, 6),
            }
        )
    _AUCTION_MONTHLY_CACHE[cache_key] = [dict(item) for item in rows]
    return rows


def auction_release_days(settings: Settings | None = None) -> list[str]:
    """返回降序排列的开盘集合竞价已发布交易日列表（按目录库文件时间戳自动缓存失效）。"""
    resolved = load_settings() if settings is None else settings
    db_file = resolved.state / (AUCTION_KIND + ".duckdb")
    if not db_file.is_file():
        return []
    cache_key = (str(db_file.resolve()), _file_sig(db_file), _file_sig(Path(str(db_file)+".wal")))
    cached = _AUCTION_DAYS_CACHE.get(cache_key)
    if cached is not None:
        return list(cached)
    days = sorted(_auction_releases(resolved), reverse=True)
    _AUCTION_DAYS_CACHE[cache_key] = list(days)
    return days


def _health_fingerprint(resolved: Settings) -> tuple[Any, ...]:
    watched: tuple[Path, ...] = (
        resolved.state / (AUCTION_KIND + ".duckdb"),
        resolved.state / "stock_minute_v1.duckdb",
        resolved.state / "stock_lhb_v1.duckdb",
        resolved.state / "ths_indices_v1.duckdb",
        resolved.reports / "closing_update_v1" / "current.json",
        resolved.reports / "market_factor_history_v1" / "current.json",
        resolved.reports / "financial_canonical_v10" / "current.json",
        Path(PROJECT_ROOT) / "config" / "target_recovery_release_v1.json",
        Path(PROJECT_ROOT) / "config" / "early_financial_release_v2.json",
    )
    watched += (resolved.reports / CAPACITY_STUDY_KIND / "current.json",)
    result: list[Any] = [str(resolved.warehouse)]
    for path in watched:
        if path.suffix==".duckdb":
            result.extend((_file_sig(path),_file_sig(Path(str(path)+".wal"))))
        else:
            try:
                result.append(path.read_bytes())
            except FileNotFoundError:
                result.append(None)
    return tuple(result)


def _catalog_span(settings, key):
    """Summarise registration directly. No file-tree walk and no full view binding on the home page."""
    path = settings.state/DOMAIN_DBS[key]
    if not path.is_file():
        return dict(available=False,latest_day=None)
    sql = {
        "opening_auction":"select count(*), min(trade_date)::varchar, max(trade_date)::varchar from auction_partitions",
        "minute_bars":"select count(*), min(trade_date)::varchar, max(trade_date)::varchar from minute_partitions",
        "ths_indices":"select count(*),min(first_date),max(last_date) from partitions where domain='quotes'",
    }
    try:
        with catalog_connection(path) as db:
            if key=="lhb":
                row = db.execute("select manifest_path,manifest_sha256 from lhb_months order by month desc limit 1").fetchone()
                if not row:
                    return dict(available=False,latest_day=None)
                current = PublicationReader(settings).json(dict(path=row[0],sha256=row[1]))
                return dict(available=bool(current["days"]),latest_day=max(current["days"],default=None))
            count,first,last = db.execute(sql[key]).fetchone()
        basis = "partitions" if key=="ths_indices" else "sessions"
        return dict(available=bool(count),first_day=first,latest_day=last,**{basis:count})
    except (OSError,ValueError,KeyError,duckdb.Error) as error:
        return dict(available=False,latest_day=None,reason=type(error).__name__)


def _summary_datasets(settings):
    from .closing_update import latest
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {key:pool.submit(_catalog_span, settings,key)
                for key in ("opening_auction","minute_bars","lhb","ths_indices")}
        close = latest(settings)
        result = {key:job.result() for key,job in jobs.items()}
    result["closing_daily"]=dict(available=bool(close),latest_day=(close or {}).get("as_of"),
                                  sessions=len((close or {}).get("dates",[])))
    return result


def workspace_health_summary(
    settings: Settings | None = None,
    *,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """返回「今日决策 / 数据与运维」首页所需的只读健康度总览（按底层库/发布指针指纹进程缓存）。"""
    resolved = load_settings() if settings is None else settings
    key = _health_fingerprint(resolved)
    if not force_refresh:
        cached = _HEALTH_SUMMARY_CACHE.get(key)
        if cached is not None:
            return cached
    registry = {"kind": "workbench_headlines_v1", "datasets": _summary_datasets(resolved)}
    study = latest_capacity_study(resolved)
    v10 = latest_financial_v10(resolved)
    current = False
    if v10:
        from .financial_canonical import validate_upstream, upstream
        try:
            validate_upstream(v10, *upstream(resolved))
            current = True
        except (OSError, KeyError, ValueError):
            current = False
    result: dict[str, Any] = {
        "registry": registry,
        "financial_canonical_v10": {
            "materialized": v10 is not None,
            "matches_upstream": current,
            "month_count": len(v10["months"]) if v10 else 0,
        },
        "has_capacity_study": study is not None,
        "capacity_window": study.get("window") if study else None,
        "capacity_generated_at": study.get("generated_at") if study else None,
    }
    if len(_HEALTH_SUMMARY_CACHE) > 16:
        _HEALTH_SUMMARY_CACHE.clear()
    if _health_fingerprint(resolved) != key:
        raise ValueError("读取健康摘要期间版本已变化，请重试")
    if not any(row.get("reason") for row in registry["datasets"].values()):
        _HEALTH_SUMMARY_CACHE[key] = result
    return result
