"""Read-only date coverage. A published day does not imply stock-level completeness."""
from __future__ import annotations

import json
from datetime import date, datetime, time, timezone, timedelta
from functools import lru_cache
from pathlib import Path

import duckdb

from . import closing_update, lhb_catalog, market_factor_store, minute_catalog, opening_auction
from .config import Settings
from .data_api import READ_DUCKDB_CONFIG, read_pinned_parquet
from .lhb_collect import START as LHB_START
from .market_cache import combined_calendar
from .market_factor_sources import selected_views
from .minute_job import START as MINUTE_START
from .published_experiments import PublicationReader

DOMAINS = {"daily": "日线", "opening_auction": "开盘竞价", "minute_bars": "1 分钟线", "lhb": "龙虎榜"}
# Earliest period in each research contract, independent of the first row that arrived.
FIRST_MONTH = {"daily": "2012-01", "opening_auction": "2020-01", "minute_bars": MINUTE_START[:7], "lhb": LHB_START[:7]}
SHANGHAI = timezone(timedelta(hours=8))
SOURCE_ERRORS = (OSError, ValueError, KeyError, TypeError, duckdb.Error)


def _year_calendar(settings, year, history):
    """Require a complete exchange calendar receipt, including non-trading dates."""
    refs = []
    reader = PublicationReader(settings)
    months = (history or {}).get("months", {})
    periods = [f"{year}-{m:02}" for m in range(1, 13)]
    for period in periods:
        if period not in months:
            continue
        core = months[period]["source"]["base_core"]
        quality = reader.json(core["quality"])
        origin = quality["calendar_source"]["reference"]
        if origin not in refs:
            refs.append(origin)
    local = settings.reports / closing_update.KIND / "calendars" / f"{year}.json"
    if local.exists():
        ref = json.loads(local.read_bytes())
        if ref not in refs:
            refs.append(ref)
    if not refs or any(ref["method"] != "get_trade_cal" or ref["params"].get("exchange") != "SH" for ref in refs):
        raise ValueError("没有可核验的上交所年度交易日历")
    days = combined_calendar(settings, refs, periods)
    return sorted(d.date().isoformat() for d in days if d.year == year)


def _daily_dates(settings, year, history):
    """Read actual non-null close dates from the pinned Core and incremental files."""
    reader = PublicationReader(settings)
    prefix = f"{year}-"
    found = set()
    closing = closing_update.latest(settings)
    if not history and not closing:
        raise ValueError("没有日线发布版本")
    # An absent archive cannot establish negative coverage before incremental tracking began.
    if not history and closing["tracking_from"] > f"{year}-01-01":
        raise ValueError("历史日线发布版本缺失")
    with duckdb.connect(config=READ_DUCKDB_CONFIG) as db:
        for period, metadata in (history or {}).get("months", {}).items():
            if not period.startswith(prefix):
                continue
            selected_views(reader, db, metadata["source"]["base_core"], ("daily_prices",))
            days = [str(row[0])[:10] for row in db.execute(
                "select distinct trade_date::date from daily_prices where close is not null"
            ).fetchall()]
            db.execute("drop view daily_prices")
            if any(not day.startswith(period + "-") for day in days):
                raise ValueError("历史日线数据越出所属月份")
            found.update(days)
    for day, meta in (closing or {}).get("days", {}).items():
        if not day.startswith(prefix):
            continue
        frame = read_pinned_parquet(reader.file(meta["data"]), columns=("trade_date", "close"))
        if not frame["trade_date"].astype(str).str.slice(0, 10).eq(day).all():
            raise ValueError("增量日线数据与所属交易日不符")
        if frame["close"].notna().any():
            found.add(day)
    return found


def _catalog_dates(settings, domain, year):
    first, last = f"{year}-01-01", f"{year}-12-31"
    if domain == "minute_bars":
        if not minute_catalog.location(settings).is_file():
            raise ValueError("缺少分钟线发布目录")
        return {row["day"] for row in minute_catalog.partitions(settings, first, last)}
    if domain == "opening_auction":
        if not (settings.state / (opening_auction.KIND + ".duckdb")).is_file():
            raise ValueError("缺少竞价发布目录")
        return {d for d in opening_auction.releases(settings) if first <= d <= last}
    if not lhb_catalog.db_path(settings).is_file():
        raise ValueError("缺少龙虎榜发布目录")
    with lhb_catalog.catalog(settings) as db:
        rows = db.execute("select distinct trade_date::date from lhb_coverage "
                          "where trade_date between ? and ?", [first, last]).fetchall()
    return {str(r[0]) for r in rows}


def _source_version(settings, year):
    pointers = (settings.reports / market_factor_store.KIND / "current.json",
                settings.reports / closing_update.KIND / "current.json",
                settings.reports / closing_update.KIND / "calendars" / f"{year}.json")
    versions = [p.read_bytes() if p.is_file() else None for p in pointers]
    for db in (settings.state / (opening_auction.KIND + ".duckdb"), minute_catalog.location(settings),
               lhb_catalog.db_path(settings)):
        for p in (db, Path(str(db) + ".wal")):
            try:
                stat = p.stat()
                versions.append((stat.st_mtime_ns, stat.st_size, stat.st_ino))
            except FileNotFoundError:
                versions.append(None)
    return tuple(versions)


@lru_cache(maxsize=96)
def _read_published_dates(settings, year, source, version):
    # Values come only from selected, versioned releases. Exceptions are never cached.
    if source == "calendar":
        try:
            _, history = market_factor_store.current_market(settings)
        except SOURCE_ERRORS:
            history = None  # An independently pinned annual calendar may still be available.
        dates = _year_calendar(settings, year, history)
    elif source == "daily":
        _, history = market_factor_store.current_market(settings)
        dates = _daily_dates(settings, year, history)
    else:
        dates = _catalog_dates(settings, source, year)
    if _source_version(settings, year) != version:
        raise ValueError("读取期间发布版本已更新")
    return dates


def _month(domain, period, calendar, observed, now):
    days = [d for d in calendar or () if d.startswith(period + "-")]
    today = now.date().isoformat()
    received = set() if observed is None else observed
    # Workbench monitoring cutoff, independent of a provider's publication time.
    evening_due = now.time() >= time(20, 30)
    due = [d for d in days if d < today or (d == today and (evening_due or d in received))]
    pending = [d for d in days if d == today and d not in due]
    future = [d for d in days if d > today]
    have = [d for d in due if d in received]
    absent = [d for d in due if d not in received]
    if period < FIRST_MONTH[domain]:
        status = "outside"
    elif observed is None or calendar is None:
        status = "unverified"
    elif not due:
        status = "pending"
    elif not absent:
        status = "complete"
    elif have:
        status = "partial"
    else:
        status = "missing"
    known = status not in ("outside", "unverified")
    return dict(month=int(period[-2:]), status=status, expected=len(due) if known else None,
                received=len(have) if known else None, received_dates=have if known else [],
                missing_dates=absent if known else [], pending_dates=pending, future_dates=future,
                calendar_dates=days)


def calendar_coverage(settings: Settings, year: int, *, now: datetime | None = None) -> dict:
    """Monthly registered trade dates, separate from row and field completeness."""
    date(year, 1, 1)
    local = (now or datetime.now(SHANGHAI))
    local = local.astimezone(SHANGHAI) if local.tzinfo is not None else local.replace(tzinfo=SHANGHAI)
    issues = []
    sources = {}
    version = _source_version(settings, year)
    try:
        calendar = _read_published_dates(settings, year, "calendar", version)
    except SOURCE_ERRORS:
        calendar = None
        issues.append("缺少可核验的完整年度交易日历，无法判断应有天数")
    for domain, label in DOMAINS.items():
        try:
            dates = _read_published_dates(settings, year, domain, version)
            if calendar is not None and dates.difference(calendar):
                raise ValueError("登记日期与交易所日历冲突")
            sources[domain] = dates
        except SOURCE_ERRORS:
            sources[domain] = None
            issues.append(f"{label}的已登记日期无法核验")
    if _source_version(settings, year) != version:
        calendar = None
        issues.append("读取期间发布版本已更新，请重新读取")
    months = {domain: [_month(domain, f"{year}-{m:02}", calendar, sources[domain], local)
                       for m in range(1, 13)] for domain in DOMAINS}
    return dict(year=year, as_of=local.strftime("%Y-%m-%d %H:%M"), domains=dict(DOMAINS), months=months,
                calendar_source="PandaData 上交所交易日历（沪深交易日参照）" if calendar is not None else "交易日历待核",
                issues=list(issues))
