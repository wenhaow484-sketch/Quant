"""Read-only date coverage. A published day does not imply stock-level completeness."""
from __future__ import annotations

from datetime import date, datetime, time, timezone, timedelta
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb

from . import closing_update, lhb_catalog, market_factor_store, minute_catalog, opening_auction
from .config import Settings
from .infra.database import READ_DUCKDB_CONFIG
from .lhb_collect import START as LHB_START
from .datasets.calendar import year_calendar as _year_calendar, calendar_key
from .infra.config import within_root
from .minute_job import START as MINUTE_START
from .infra.publication import PublicationReader

DOMAINS = {"daily": "日线", "opening_auction": "开盘竞价", "minute_bars": "1 分钟线", "lhb": "龙虎榜"}
# Earliest period in each research contract, independent of the first row that arrived.
FIRST_MONTH = {"daily": "2012-01", "opening_auction": "2020-01", "minute_bars": MINUTE_START[:7], "lhb": LHB_START[:7]}
SHANGHAI = timezone(timedelta(hours=8))
SOURCE_ERRORS = (OSError, ValueError, KeyError, TypeError, duckdb.Error)


def _verified_prices(settings, item):
    """Verify each partition independently, with one reader per thread."""
    key,metadata = item
    reader = PublicationReader(settings)
    if len(key)==10:
        return [(reader.file(metadata["data"]).as_posix(), key)]
    selected = metadata["source"]["base_core"]
    root = within_root(settings.warehouse, selected["root"])
    manifest = reader.json(selected["manifest"])
    if not root.is_relative_to(settings.core) or manifest["research_ready"] is not False:
        raise ValueError("历史日线位置或范围不符")
    result = []
    for part in manifest["files"]:
        if part["table"]=="daily_prices":
            rel = within_root(root,part["path"]).relative_to(settings.warehouse).as_posix()
            result.append((reader.file(dict(path=rel,sha256=part["sha256"])).as_posix(), key))
    if not result:
        raise ValueError("缺少历史日线文件")
    return result


def _daily_dates(settings, year, history):
    """Read actual non-null close dates from the pinned Core and incremental files."""
    found = set()
    closing = closing_update.latest(settings)
    if not history and not closing:
        raise ValueError("没有日线发布版本")
    if not history and closing["tracking_from"] > f"{year}-01-01":
        raise ValueError("历史日线发布版本缺失")
    history_files, day_files = {}, {}
    parts = [item for group in ((history or {}).get("months", {}), (closing or {}).get("days", {}))
             for item in group.items() if item[0].startswith(f"{year}-")]
    # Overlap Windows path resolution, disk reads and hashing. SQL starts only after all files pass.
    with ThreadPoolExecutor(max_workers=3) as pool:
        for verified in pool.map(lambda p: _verified_prices(settings,p),parts):
            for path,key in verified:
                if path in history_files or path in day_files:
                    raise ValueError("不同日期复用相同日线文件")
                selected = day_files if len(key)==10 else history_files
                selected[path]=key
    # Scan only two columns in one batch per physical schema. Validate the day of each file.
    with duckdb.connect(config=READ_DUCKDB_CONFIG) as db:
        for files, width in ((history_files,7),(day_files,10)):
            if not files:
                continue
            rows = db.execute("""select filename,trade_date::date,count(close)
                from read_parquet(?,filename=true,hive_partitioning=false,union_by_name=true)
                group by filename,trade_date::date""",[list(files)]).fetchall()
            seen = set()
            for name, stamp, count in rows:
                path = Path(name).as_posix()
                if stamp is None or str(stamp)[:width]!=files.get(path):
                    raise ValueError("日线超出原始发布月份或日期")
                seen.add(path)
                if count:
                    found.add(str(stamp))
            if seen != files.keys():
                raise ValueError("存在无记录的已登记日线文件")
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
        return set(opening_auction.releases(settings,first,last))
    if not lhb_catalog.db_path(settings).is_file():
        raise ValueError("缺少龙虎榜发布目录")
    from .datasets.lhb import manifest_refs, monthly
    months = monthly(settings,manifest_refs(settings,first,last))
    return {d for part in months.values() for d in part["days"]}


def _source_version(settings, year):
    versions = list(calendar_key(settings, year))
    for db in (settings.state / (opening_auction.KIND + ".duckdb"), minute_catalog.location(settings),
               lhb_catalog.db_path(settings)):
        for p in (db, Path(str(db) + ".wal")):
            try:
                stat = p.stat()
                versions.append((stat.st_mtime_ns, stat.st_size, stat.st_ino, stat.st_ctime_ns))
            except FileNotFoundError:
                versions.append(None)
    return tuple(versions)


def _input_key(source, version):
    if source=="calendar":
        return version[:3]
    if source=="daily":
        return version[:2]
    index = {"opening_auction":3,"minute_bars":5,"lhb":7}[source]
    return version[index:index+2]


def _read_published_dates(settings, year, source, version):
    return _read_one(settings,year,source,_input_key(source,version))


@lru_cache(maxsize=96)
def _read_one(settings,year,source,key):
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
    if _input_key(source,_source_version(settings,year)) != key:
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


@lru_cache(maxsize=32)
def _parallel_read(settings, year, version):
    # Do not cache unavailable evidence. A transient catalog lock should clear on the next rerun.
    with ThreadPoolExecutor(max_workers=5) as pool:
        jobs = {source:pool.submit(_read_published_dates, settings, year, source, version)
                for source in ("calendar",*DOMAINS)}
    return {k:job.result() for k,job in jobs.items()}


def _annual_sources(settings,year,version):
    try:
        return _parallel_read(settings,year,version)
    except SOURCE_ERRORS:
        values = {}
        for key in ("calendar",*DOMAINS):
            try:
                values[key] = _read_published_dates(settings,year,key,version)
            except SOURCE_ERRORS:
                pass
        return values


def calendar_coverage(settings: Settings, year: int, *, now: datetime | None = None) -> dict:
    """Monthly registered trade dates, separate from row and field completeness."""
    date(year, 1, 1)
    local = (now or datetime.now(SHANGHAI))
    local = local.astimezone(SHANGHAI) if local.tzinfo is not None else local.replace(tzinfo=SHANGHAI)
    issues = []
    sources = {}
    version = _source_version(settings, year)
    try:
        values = _annual_sources(settings,year,version)
    except SOURCE_ERRORS:
        values = {}
    calendar = values.get("calendar")
    if calendar is None:
        issues.append("缺少可核验的完整年度交易日历，无法判断应有天数")
    for domain, label in DOMAINS.items():
        dates = values.get(domain)
        if dates is None or (calendar is not None and dates.difference(calendar)):
            sources[domain] = None
            issues.append(f"{label}的已登记日期无法核验")
        else:
            sources[domain] = dates
    if _source_version(settings, year) != version:
        calendar = None
        issues.append("读取期间发布版本已更新，请重新读取")
    months = {domain: [_month(domain, f"{year}-{m:02}", calendar, sources[domain], local)
                       for m in range(1, 13)] for domain in DOMAINS}
    return dict(year=year, as_of=local.strftime("%Y-%m-%d %H:%M"), domains=dict(DOMAINS), months=months,
                calendar_source="PandaData 上交所交易日历（沪深交易日参照）" if calendar is not None else "交易日历待核",
                issues=list(issues))
