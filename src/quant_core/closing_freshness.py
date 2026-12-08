"""Shared exchange-calendar check for closing publications and dated holdings."""
from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

import duckdb

from . import closing_update

CHINA_TZ = timezone(timedelta(hours=8))


def expected_latest_weekday_close(
    now: datetime | None = None,
    *,
    publish_cutoff: time = time(20, 30),
    calendar_days: Sequence[str] | None = None,
    calendar_range: tuple[str, str] | None = None,
) -> date | None:
    """最新应发布日。只有日历已覆盖今天和截止日期，才可据其判断休市。"""
    current = (now or datetime.now(CHINA_TZ)).astimezone(CHINA_TZ)
    today = current.date()
    cutoff_day = today if current.time() >= publish_cutoff else today - timedelta(days=1)
    sessions = sorted(date.fromisoformat(d) for d in calendar_days or ())
    if not sessions:
        return None
    if calendar_range is None:
        first, last = sessions[0], sessions[-1]
    else:
        first, last = (date.fromisoformat(d) for d in calendar_range)
    if not first <= cutoff_day <= today <= last:
        return None
    return max((d for d in sessions if first <= d <= cutoff_day), default=None)


def closing_freshness_status(
    quote_as_of: str | None,
    archive_as_of: str | None,
    *,
    now: datetime | None = None,
    max_weekday_lag: int = 1,
    publish_cutoff: time = time(20, 30),
    calendar_days: Sequence[str] | None = None,
    calendar_range: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """共用盘后日期结论。editable_day 仅指经过交易日历与两份发布共同确认的持仓登记日。"""
    current = (now or datetime.now(CHINA_TZ)).astimezone(CHINA_TZ)
    today = current.date().isoformat()
    sessions = set(calendar_days or ())
    expected_date = expected_latest_weekday_close(
        current, publish_cutoff=publish_cutoff, calendar_days=calendar_days, calendar_range=calendar_range,
    )
    expected = expected_date.isoformat() if expected_date is not None else None

    def status(level: str, state: str, label: str, message: str, *,
               lag: int | None = None, editable: str | None = None) -> dict[str, Any]:
        return dict(level=level, state=state, label=label, message=message,
                    expected_weekday=expected, weekday_lag=lag, editable_day=editable)

    if not quote_as_of or not archive_as_of:
        return status("stale", "missing", "缺发布", "缺少盘后行情或选股榜单，持仓登记暂不可用。")
    if quote_as_of != archive_as_of:
        return status("warning", "misaligned", "日期未对齐",
                      f"榜单已发布至 {archive_as_of}，收盘行情已发布至 {quote_as_of}，待日期对齐。")
    if expected is None:
        return status("warning", "calendar_unknown", "日历待核",
                      f"无法从已核验的交易日历确认今天和最近应发布日。现有榜单 {archive_as_of} 只读。")
    early_release = archive_as_of == today and today in sessions and current.time() >= time(15)
    if archive_as_of > expected and not early_release:
        return status("warning", "unexpected_date", "发布日期待核",
                      f"发布日 {archive_as_of} 超出已收盘交易日，持仓登记暂不可用。")
    if archive_as_of < expected:
        lag = sum(archive_as_of < day <= expected for day in sessions)
        # Only claim an exact lag when the whole gap is covered by the calendar.
        first = calendar_range[0] if calendar_range is not None else min(sessions)
        exact_lag = lag if archive_as_of >= first else None
        delay = f"滞后 {exact_lag} 个交易日" if exact_lag is not None else "尚未更新"
        return status("stale" if lag > max_weekday_lag else "warning", "late", "榜单已过期",
                      f"行情与榜单均停留在 {archive_as_of}，应发布至 {expected}，{delay}。持仓登记暂不可用。",
                      lag=exact_lag)
    if today not in sessions:
        return status("ok", "holiday", "休市 · 最近榜已核",
                      f"今日休市，最近已发布榜单为 {archive_as_of}。", lag=0, editable=archive_as_of)
    if archive_as_of < today and current.time() >= time(15):
        return status("ok", "pending_release", "今日待发布",
                      f"{today} 已收盘，盘后榜单预计 {publish_cutoff:%H:%M} 发布。上一交易日 {archive_as_of} 可回看。",
                      lag=0)
    return status("ok", "up_to_date", "已更新", f"最近已发布收盘日为 {archive_as_of}。", lag=0, editable=archive_as_of)


def publication_freshness(settings, close, archive, *, now=None):
    """Use the checked exchange calendar through today, including explicit non-trading days."""
    local = (now or datetime.now(CHINA_TZ)).astimezone(CHINA_TZ)
    days, coverage = None, None
    if close and archive:
        try:
            # plan validates every natural date against local receipts. Ask it to include
            # today even before market close; the freshness rule applies the real clock.
            calendar = closing_update.plan(settings, now=local.replace(hour=23, minute=59), write_calendar=False)
            days = calendar['dates']
            coverage = (calendar['tracking_from'], calendar['through'])
        except (KeyError, TypeError, ValueError, OSError, duckdb.Error):
            pass
    return closing_freshness_status((close or {}).get('as_of'), (archive or {}).get('as_of'),
                                    now=local, calendar_days=days, calendar_range=coverage)
