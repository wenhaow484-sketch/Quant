"""Exchange sessions shared by strict market queries and the coverage dashboard."""

from __future__ import annotations

from functools import lru_cache
import json

from .. import closing_update, market_factor_store
from ..infra.publication import PublicationReader
from ..market_cache import combined_calendar


def _calendar_path(settings, year):
    return settings.reports / closing_update.KIND / "calendars" / f"{year}.json"


def calendar_key(settings, year):
    paths = (
        settings.reports / market_factor_store.KIND / "current.json",
        settings.reports / closing_update.KIND / "current.json",
        _calendar_path(settings, year),
    )
    return tuple(p.read_bytes() if p.is_file() else None for p in paths)


def year_calendar(settings, year, history):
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
    local = _calendar_path(settings, year)
    if local.exists():
        ref = json.loads(local.read_bytes())
        if ref not in refs:
            refs.append(ref)
    if not refs or any(
        ref["method"] != "get_trade_cal" or ref["params"].get("exchange") != "SH" for ref in refs
    ):
        raise ValueError("没有可核验的上交所年度交易日历")
    days = combined_calendar(settings, refs, periods)
    return sorted(d.date().isoformat() for d in days if d.year == year)


@lru_cache(maxsize=32)
def _published_calendar(settings, year, key):
    _, history = market_factor_store.current_market(settings)
    calendar = year_calendar(settings, year, history)
    if not calendar:
        raise ValueError(f"{year} 年没有可核准的交易日历")
    if key != calendar_key(settings, year):
        raise ValueError("读取期间交易日历已更新")
    return tuple(calendar)


def exchange_sessions(settings, start, end):
    years = range(int(start[:4]), int(end[:4]) + 1)
    keys = {year: calendar_key(settings, year) for year in years}
    days = [
        day
        for year in years
        for day in _published_calendar(settings, year, keys[year])
        if start <= day <= end
    ]
    if any(keys[y] != calendar_key(settings, y) for y in years):
        raise ValueError("读取期间交易日历已更新")
    return days
