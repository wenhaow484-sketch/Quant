"""面向研究、工作台与 AI 代理的唯一权威只读数据门面（Golden Path）。

统一收口日线收盘、1 分钟行情、开盘集合竞价、PIT 财务特征与龙虎榜的只读查询入口，
屏蔽底层多套历史发布指针、默认旧版本陷阱（如 ml_finance_data 默认 v4）与空研究视图（lake research.*）。
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any
import warnings

import duckdb
import pandas as pd

from .config import PROJECT_ROOT, Settings, load_settings

READ_DUCKDB_CONFIG: dict[str, str | bool | int | float | list[str]] = {
    "threads": 2,
    "memory_limit": "384MB",
    "temp_directory": "",
    "autoload_known_extensions": False,
    "autoinstall_known_extensions": False,
}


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

FINANCIAL_LATEST_VERSION = "target_recovery_v1"
SUPPORTED_FINANCIAL_VERSIONS: tuple[str, ...] = (
    "latest",
    "target_recovery_v1",
    "v9",
    "v8",
    "v7",
    "v6",
    "v5",
    "v4",
)


def _resolve_settings(settings: Settings | None) -> Settings:
    return load_settings() if settings is None else settings


def ths_index_status(settings: Settings | None = None) -> dict[str, Any]:
    """Local publication dates for the index directory, quotes and independently checked lists."""
    from . import ths_index_store

    return ths_index_store.status(_resolve_settings(settings))


def read_ths_index_directory(settings: Settings, day: str) -> list[dict]:
    """Last directory observed for an effective date on or before day. Each row carries that date."""
    from . import ths_index_store

    return ths_index_store.published_directory(settings, date.fromisoformat(day).isoformat())


def read_ths_index_ranking(settings: Settings, day: str, group: str) -> list[dict]:
    """Indices in the selected list, including rows with missing quotes or breadth on this date."""
    from . import ths_index_members, ths_index_store

    allowed = {"combined", "concept", "industry"} if group == "combined" else {group}
    directory = {}
    # Insert the directly matched screen rows last so their evidence takes precedence.
    for entry in sorted(read_ths_index_directory(settings, day), key=lambda r: r["group"] == "combined"):
        if (entry["group"] in allowed and (not entry["start_date"] or str(entry["start_date"]) <= day)
                and (not entry["end_date"] or str(entry["end_date"]) > day)):
            directory[entry["index_code"]] = entry
    if not directory:
        return []
    quotes = {r["index_code"]: r for r in ths_index_store.read_quotes(settings, day)}
    breadth = {r["index_code"]: r for r in ths_index_members.read_breadth(settings, day)}
    rows = []
    for code, entry in directory.items():
        price = quotes.get(code, {})
        counts = breadth.get(code, {})
        rows.append(entry | price | counts | {
            "trade_date": day, "directory_date": entry["trade_date"], "scope": entry["scope"],
            "directory_scope": entry["scope"], "breadth_scope": counts.get("scope"),
            "quote_receipt_id": price.get("receipt_id"), "breadth_receipt_id": counts.get("receipt_id"),
        })
    return sorted(rows, key=lambda r: (r.get("pct_change") is None, -(r.get("pct_change") or 0), r["index_code"]))


def read_ths_index_members(settings: Settings, day: str, index_code: str, kind: str = "index") -> list[dict]:
    from . import ths_index_members

    if kind not in {"index", "block"}:
        raise ValueError("kind must be index or block")
    return ths_index_members.read_members(settings, date.fromisoformat(day).isoformat(), index_code, kind=kind)


def ths_index_member_coverage(settings: Settings, day: str) -> dict:
    from . import ths_index_members

    return ths_index_members.coverage_status(settings, day=date.fromisoformat(day).isoformat())


def ths_index_continuity(settings: Settings) -> dict:
    from .ths_index_continuity import continuity_status

    return continuity_status(settings)


def ths_index_quote_coverage(settings: Settings, start: str, end: str, *, wind: bool = False) -> dict:
    """Count complete and partial published index-days against the known index lifetimes."""
    from .ths_index_job import coverage

    return coverage(settings, start, end, wind=wind)


def ths_index_interval_status(settings: Settings, start: str, end: str) -> dict:
    from .ths_index_members import interval_status

    return interval_status(settings, start, end)


def read_closing_day(
    settings: Settings | None = None,
    day: str | None = None,
) -> pd.DataFrame:
    """读取已发布盘后日线（默认最新已发布收盘日），按 stock_code 升序返回。"""
    from . import closing_update

    resolved = _resolve_settings(settings)
    release = closing_update.latest(resolved)
    if not release:
        raise FileNotFoundError("尚无已发布的盘后收盘数据（closing_update_v1）")
    target = day or release["as_of"]
    if target not in release["days"]:
        raise KeyError(f"盘后发布中不包含交易日 {target}（当前范围 {release['dates'][0]}..{release['as_of']}）")
    frame = closing_update.load_day(resolved, target, release=release)
    frame.attrs["dataset"] = "closing_update_v1"
    frame.attrs["trade_date"] = target
    frame.attrs["release_sha256"] = release["release"]["sha256"]
    return frame


def read_closing_range(
    settings: Settings | None = None,
    *,
    day_from: str,
    day_to: str,
    symbols: list[str] | tuple[str, ...] | None = None,
) -> pd.DataFrame:
    """按日期区间读取已发布的盘后日线分区并合并，支持股票代码过滤。"""
    from . import closing_update

    start = date.fromisoformat(day_from).isoformat()
    end = date.fromisoformat(day_to).isoformat()
    if start > end:
        raise ValueError("day_from 不能晚于 day_to")
    resolved = _resolve_settings(settings)
    release = closing_update.latest(resolved)
    if not release:
        raise FileNotFoundError("尚无已发布的盘后收盘数据（closing_update_v1）")
    days = [d for d in release["dates"] if start <= d <= end]
    if not days:
        return pd.DataFrame()
    wanted = {code.strip().upper() for code in symbols} if symbols else None
    parts: list[pd.DataFrame] = []
    for day in days:
        frame = closing_update.load_day(resolved, day, release=release)
        if wanted is not None:
            frame = frame.loc[frame["stock_code"].isin(wanted)]
        parts.append(frame)
    result = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
    result.attrs["dataset"] = "closing_update_v1"
    result.attrs["range"] = (days[0], days[-1])
    result.attrs["release_sha256"] = release["release"]["sha256"]
    return result


def _minute_partitions(settings: Settings | None, start: str, end: str, adjustment: str):
    from . import minute_catalog
    from .published_experiments import PublicationReader

    first, last = date.fromisoformat(start).isoformat(), date.fromisoformat(end).isoformat()
    if first > last:
        raise ValueError("day_from 不能晚于 day_to")
    if adjustment not in (*minute_catalog.TABLES, minute_catalog.DERIVED):
        raise ValueError("invalid_minute_query")
    resolved = _resolve_settings(settings)
    catalog = minute_catalog.derived_partitions if adjustment == minute_catalog.DERIVED else minute_catalog.partitions
    return PublicationReader(resolved), list(reversed(catalog(resolved, first, last)))


def _minute_batches(reader, partitions, adjustment: str, symbol: str | None, limit: int | None):
    where = " WHERE stock_code = ?" if symbol else ""
    order = "stock_code, adjustment" if adjustment == "coverage" else "security_id, bar_time"
    remaining = limit
    for part in partitions:
        ref = part["ref"]
        path = reader.file(reader.json(ref)["files"][adjustment])
        params = [str(path), *([symbol] if symbol else [])]
        sql = f"SELECT * FROM read_parquet(?, hive_partitioning=false){where} ORDER BY {order}"
        with duckdb.connect(config=READ_DUCKDB_CONFIG) as db:
            cursor = db.execute(sql, params) if remaining is None else db.execute(sql + " LIMIT ?", [*params, remaining])
            names = [column[0] for column in cursor.description]
            while rows := cursor.fetchmany(16_384):
                frame = pd.DataFrame.from_records(rows, columns=names)
                frame.attrs.update(dataset="stock_minute_v1", adjustment=adjustment, trade_date=part["day"],
                                   release_sha256=ref["sha256"])
                yield frame
                if remaining is not None:
                    remaining -= len(frame)
                    if remaining == 0:
                        return


def _minute_count(reader, partitions, adjustment: str, symbol: str | None) -> int:
    total = 0
    with duckdb.connect(config=READ_DUCKDB_CONFIG) as db:
        for part in partitions:
            manifest = reader.json(part["ref"])
            stats = manifest.get("statistics", {})
            stats = stats if adjustment == "post_derived" else stats.get(adjustment, {})
            if not symbol and "rows" in stats:
                total += int(stats["rows"])
                continue
            path = str(reader.file(manifest["files"][adjustment]))
            sql = "SELECT count(*) FROM read_parquet(?, hive_partitioning=false)"
            count = db.execute(sql + " WHERE stock_code = ?", [path, symbol]) if symbol else db.execute(sql, [path])
            (matched,) = count.fetchall()[0]
            total += matched
    return total


def iter_minute_batches(
    settings: Settings | None = None,
    *,
    day_from: str,
    day_to: str,
    adjustment: str = "plain",
    symbol: str | None = None,
) -> Iterator[pd.DataFrame]:
    """固定本次选择的已发布日分区，按日期顺序读取，每批最多 16,384 行。"""
    reader, parts = _minute_partitions(settings, day_from, day_to, adjustment)
    return _minute_batches(reader, parts, adjustment, symbol.strip().upper() if symbol else None, None)


def read_minute(
    settings: Settings | None = None,
    *,
    day_from: str,
    day_to: str,
    adjustment: str = "plain",
    symbol: str | None = None,
    limit: int | None = None,
) -> pd.DataFrame:
    """默认完整读回已发布的分钟分区。指定 limit 时标注返回和匹配的行数；大区间可用 iter_minute_batches。"""
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
        raise ValueError("limit 须为正整数")
    reader, parts = _minute_partitions(settings, day_from, day_to, adjustment)
    code = symbol.strip().upper() if symbol else None
    chunks = list(_minute_batches(reader, parts, adjustment, code, limit))
    frame = pd.concat(chunks, ignore_index=True) if chunks else pd.DataFrame()
    returned = len(frame)
    total = _minute_count(reader, parts, adjustment, code) if limit is not None and returned == limit else returned
    frame.attrs = dict(dataset="stock_minute_v1", adjustment=adjustment,
                       release_sha256_by_day={p["day"]: p["ref"]["sha256"] for p in parts},
                       total_rows=total, returned_rows=returned, truncated=returned < total)
    if returned < total:
        warnings.warn(f"read_minute({day_from}..{day_to}) 已按 limit={limit} 截断：返回 {returned:,} / {total:,} 行",
                      UserWarning, stacklevel=2)
    return frame


def read_auction(
    settings: Settings | None = None,
    *,
    day_from: str,
    day_to: str,
    stock_code: str | None = None,
    verified_only: bool = True,
    limit: int | None = None,
) -> pd.DataFrame:
    """只读查询正式开盘集合竞价视图。

    默认 verified_only=True（仅返回独立核准行），默认 limit=None（完整返回，避免跨日静默截断）。
    若显式指定 limit（如页面预览），在 frame.attrs 中始终写入 total_rows / returned_rows / truncated，
    并在发生截断时发出 UserWarning。
    """
    from . import opening_auction

    start = date.fromisoformat(day_from).isoformat()
    end = date.fromisoformat(day_to).isoformat()
    if start > end:
        raise ValueError("day_from 不能晚于 day_to")
    if limit is not None and not 1 <= limit <= 500_000:
        raise ValueError("limit 须在 1 到 500,000 之间")
    resolved = _resolve_settings(settings)
    db_file = resolved.state / (opening_auction.KIND + ".duckdb")
    if not db_file.is_file():
        empty = pd.DataFrame()
        empty.attrs.update(
            dataset=opening_auction.KIND,
            verified_only=verified_only,
            total_rows=0,
            returned_rows=0,
            truncated=False,
        )
        return empty
    clauses = ["trade_date BETWEEN ? AND ?"]
    params: list[Any] = [start, end]
    if stock_code:
        clauses.append("stock_code = ?")
        params.append(stock_code.strip().upper())
    with opening_auction.catalog(resolved, read_only=True) as db:
        has_public = bool(
            db.execute("SELECT 1 FROM duckdb_views() WHERE view_name='opening_auction_daily'").fetchone()
        )
        if not has_public:
            empty = pd.DataFrame()
            empty.attrs.update(
                dataset=opening_auction.KIND,
                verified_only=verified_only,
                total_rows=0,
                returned_rows=0,
                truncated=False,
            )
            return empty
        cols = [row[0] for row in db.execute("DESCRIBE opening_auction_daily").fetchall()]
        has_verification = "verification_status" in cols
        if verified_only:
            if has_verification:
                clauses.append("verification_status = 'verified'")
            else:
                clauses.append("status IN ('traded', 'no_trade')")
        where = " AND ".join(clauses)
        count_row = db.execute(f"SELECT COUNT(*) FROM opening_auction_daily WHERE {where}", params).fetchone()
        total_rows = int(count_row[0]) if count_row is not None else 0
        if limit is None:
            frame = db.execute(
                f"SELECT * FROM opening_auction_daily WHERE {where} ORDER BY trade_date, stock_code",
                params,
            ).df()
        else:
            frame = db.execute(
                f"SELECT * FROM opening_auction_daily WHERE {where} ORDER BY trade_date, stock_code LIMIT ?",
                [*params, limit],
            ).df()
    returned_rows = int(len(frame))
    truncated = returned_rows < total_rows
    frame.attrs["dataset"] = opening_auction.KIND
    frame.attrs["verified_only"] = verified_only
    frame.attrs["total_rows"] = total_rows
    frame.attrs["returned_rows"] = returned_rows
    frame.attrs["truncated"] = truncated
    if truncated:
        warnings.warn(
            f"read_auction({start}..{end}) 已按 limit={limit} 截断：实际共 {total_rows:,} 行，仅返回 {returned_rows:,} 行；"
            "研究查询请省略 limit（默认完整返回）",
            UserWarning,
            stacklevel=2,
        )
    return frame


def read_pinned_auction_capacity(settings: Settings, manifests: dict[str, dict[str, str]]) -> pd.DataFrame:
    """Read only independently verified base observations from the selected daily releases."""
    from .published_experiments import PublicationReader

    reader = PublicationReader(settings)
    paths = []
    expected = {}
    for day, ref in sorted(manifests.items()):
        manifest = reader.json(ref)
        if manifest["trade_date"] != day or manifest["kind"] != "stock_opening_auction_v1":
            raise ValueError("竞价输入清单日期或类型不一致")
        path = reader.file(manifest["data"])
        expected[path] = (day, int(manifest["expected"]))
        paths.append(path.as_posix())
    if not paths:
        raise ValueError("缺少已固定的竞价日分区")
    with duckdb.connect() as con:
        observed = con.execute("""
            SELECT filename, min(trade_date)::VARCHAR, max(trade_date)::VARCHAR, count(*), count(trade_date)
            FROM read_parquet(?, filename=true, union_by_name=true, hive_partitioning=false)
            GROUP BY filename
        """, [paths]).fetchall()
        if len(observed) != len(expected) or any(
            low != high or n != dated or expected.get(Path(name).resolve()) != (low, n)
            for name, low, high, n, dated in observed
        ):
            raise ValueError("竞价物理分区的日期或行数与冻结清单不一致")
        return con.execute("""
            SELECT trade_date::VARCHAR AS trade_date, security_id,
                   CASE WHEN status='no_trade' THEN 0.0 ELSE auction_amount_cny END AS auction_amount_cny,
                   TRUE AS auction_verified
            FROM read_parquet(?, union_by_name=true, hive_partitioning=false)
            WHERE status IN ('traded','no_trade')
        """, [paths]).df()


def read_financial(
    settings: Settings | None = None,
    *,
    month: str,
    version: str = "latest",
    price_volume_only: bool = False,
    include_fallback: bool = False,
) -> pd.DataFrame:
    """按不可变发布读取月度 PIT 财务特征。

    version='latest' 自动路由至当前最新已核验版本（target_recovery_v1），
    彻底消除 ml_finance_data.load_month 默认退回旧版 v4 的隐患。
    """
    if version not in SUPPORTED_FINANCIAL_VERSIONS:
        raise ValueError(f"不支持的财务发布版本 {version}，可选: {SUPPORTED_FINANCIAL_VERSIONS}")
    resolved = _resolve_settings(settings)
    actual_version = FINANCIAL_LATEST_VERSION if version == "latest" else version
    if actual_version == "target_recovery_v1":
        if include_fallback:
            raise ValueError("target_recovery_v1 不支持 include_fallback；请显式指定 v4..v9")
        # 优先读取单层物化版 financial_canonical_v10（零四层补丁开销），未物化时透明回退 target_recovery_panel
        from . import financial_canonical

        canonical = financial_canonical.latest_release(resolved)
        if canonical is not None and month in canonical["months"]:
            return financial_canonical.load_month(resolved, month, price_volume_only=price_volume_only)
        from . import target_recovery_panel

        frame = target_recovery_panel.load_month(resolved, month, price_volume_only=price_volume_only)
        frame.attrs["dataset"] = "target_recovery_v1"
        frame.attrs["month"] = month
        return frame
    from . import ml_finance_data

    frame = ml_finance_data.load_month(
        month,
        settings=resolved,
        price_volume_only=price_volume_only,
        include_fallback=include_fallback,
        version=actual_version,
    )
    frame.attrs["dataset"] = f"ml_finance_{actual_version}"
    return frame


def read_lhb(
    settings: Settings | None = None,
    *,
    day: str | None = None,
    symbol: str | None = None,
    day_from: str | None = None,
    day_to: str | None = None,
) -> dict[str, pd.DataFrame]:
    """只读查询已发布龙虎榜事件、席位与覆盖表，返回 DataFrame 字典。"""
    from . import lhb_catalog, lhb_collect

    resolved = _resolve_settings(settings)
    if not lhb_catalog.db_path(resolved).is_file():
        return {"events": pd.DataFrame(), "seats": pd.DataFrame(), "coverage": pd.DataFrame()}
    result = lhb_catalog.query(
        resolved,
        day=day,
        symbol=symbol,
        first=day_from or lhb_collect.START,
        last=day_to or lhb_collect.END,
    )
    return {
        "events": pd.DataFrame(result["events"]),
        "seats": pd.DataFrame(result["seats"]),
        "coverage": pd.DataFrame(result["coverage"]),
    }


def dataset_inventory(settings: Settings | None = None) -> dict[str, dict[str, Any]]:
    """返回当前数据仓内各正式域的只读可用状态与推荐读入口，供新会话 AI 与工作台快速摸底。"""
    import json

    from . import (
        closing_update,
        early_financial_live,
        lhb_catalog,
        market_factor_store,
        minute_catalog,
        opening_auction,
    )
    from .published_experiments import PublicationReader

    resolved = _resolve_settings(settings)
    reader = PublicationReader(resolved)
    inventory: dict[str, dict[str, Any]] = {}

    hist_months: list[str] = []
    hist_core_months = 0
    try:
        _, mf_body = market_factor_store.current_market(resolved)
        if isinstance(mf_body, dict):
            hist_months = sorted(str(m) for m in (mf_body.get("months") or {}))
            hist_core_months = len(mf_body.get("core_months") or {})
    except (OSError, ValueError, KeyError):
        hist_months = []
    inventory["historical_daily"] = {
        "available": bool(hist_months),
        "months": len(hist_months),
        "core_months": hist_core_months or len(hist_months),
        "first_month": hist_months[0] if hist_months else None,
        "latest_month": hist_months[-1] if hist_months else None,
        "reader": "quant_core.market_factor_store.current_market / market_factor_sources",
    }

    closing = closing_update.latest(resolved)
    inventory["closing_daily"] = {
        "available": closing is not None,
        "sessions": len(closing["dates"]) if closing else 0,
        "first_day": closing["dates"][0] if closing and closing["dates"] else None,
        "latest_day": closing["as_of"] if closing else None,
        "reader": "quant_core.data_api.read_closing_day / read_closing_range",
    }

    auction_releases = opening_auction.releases(resolved)
    auction_days = sorted(auction_releases)
    inventory["opening_auction"] = {
        "available": bool(auction_days),
        "sessions": len(auction_days),
        "first_day": auction_days[0] if auction_days else None,
        "latest_day": auction_days[-1] if auction_days else None,
        "reader": "quant_core.data_api.read_auction(verified_only=True)",
    }

    minute_db = minute_catalog.location(resolved)
    minute_parts = minute_catalog.partitions(resolved, "2000-01-01", "2100-01-01") if minute_db.is_file() else []
    inventory["minute_bars"] = {
        "available": bool(minute_parts),
        "sessions": len(minute_parts),
        "first_day": minute_parts[-1]["day"] if minute_parts else None,
        "latest_day": minute_parts[0]["day"] if minute_parts else None,
        "reader": "quant_core.data_api.read_minute",
    }

    lhb_info = lhb_catalog.status(resolved, billing=False) if lhb_catalog.db_path(resolved).is_file() else None
    inventory["lhb"] = {
        "available": bool(lhb_info and lhb_info.get("sessions")),
        "sessions": int(lhb_info["sessions"]) if lhb_info else 0,
        "first_day": str(lhb_info["first"]) if lhb_info and lhb_info.get("first") else None,
        "latest_day": str(lhb_info["last"]) if lhb_info and lhb_info.get("last") else None,
        "reader": "quant_core.data_api.read_lhb",
    }

    target_pin = Path(PROJECT_ROOT) / "config" / "target_recovery_release_v1.json"
    v9_pin = Path(PROJECT_ROOT) / "config" / "ml_complete_release_v9.json"
    fin_months: list[str] = []
    if target_pin.is_file():
        try:
            pin_doc = json.loads(target_pin.read_bytes())
            panel = reader.json(pin_doc["panel"])
            fin_months = sorted(str(m) for m in reader.json(panel["outputs"]["months"]))
        except (OSError, ValueError, KeyError):
            fin_months = []
    inventory["financial_pit"] = {
        "available": target_pin.is_file() or v9_pin.is_file(),
        "latest_version": FINANCIAL_LATEST_VERSION if target_pin.is_file() else ("v9" if v9_pin.is_file() else None),
        "months": len(fin_months),
        "first_month": fin_months[0] if fin_months else None,
        "latest_month": fin_months[-1] if fin_months else None,
        "reader": "quant_core.data_api.read_financial(month=..., version='latest')",
    }

    early_fin_pin = Path(PROJECT_ROOT) / "config" / "early_financial_release_v2.json"
    early_fin_months: list[str] = []
    if early_fin_pin.is_file():
        try:
            early_ref = json.loads(early_fin_pin.read_bytes())
            early_report, _, _ = early_financial_live.current(reader, early_ref)
            early_fin_months = sorted(str(m) for m in (early_report.get("months") or {}))
        except (OSError, ValueError, KeyError):
            early_fin_months = []
    inventory["early_financial"] = {
        "available": bool(early_fin_months),
        "months": len(early_fin_months),
        "first_month": early_fin_months[0] if early_fin_months else None,
        "latest_month": early_fin_months[-1] if early_fin_months else None,
        "reader": "quant_core.early_financial_live.current",
    }
    return inventory
