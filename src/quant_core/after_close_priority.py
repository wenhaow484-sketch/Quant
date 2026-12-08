"""Local, read-only admission of historical transfers after the evening publications."""
from datetime import datetime, time

import duckdb

from . import closing_update, lhb_daily, minute_catalog
from .minute_acceptance import inspect_day
from .minute_source import build_plan, day_reference
from .request_control import BILLING_TIMEZONE
from .workbench_stock_coverage import audit_stock_day


def _minute_ready(settings, day, expected):
    if not minute_catalog.partitions(settings, day, day):
        return False
    plan = build_plan(settings, day, day)
    roster = day_reference(settings, day, plan["days"][day])
    return len(roster) == expected and inspect_day(settings, day, roster)["complete"]


def _auction_ready(settings, day, expected):
    check = audit_stock_day(settings, "opening_auction", day)
    return check["expected"] == expected and check["status"] == "complete"


def _lhb_ready(settings, day):
    return lhb_daily.read_day(settings, day)["state"] == "accepted"


def history_admission(settings, now=None):
    """A holiday inherits the last trading day's status; an unknown calendar stays closed."""
    now = (now or datetime.now(BILLING_TIMEZONE)).astimezone(BILLING_TIMEZONE)
    today = now.date().isoformat()
    errors = (OSError, ValueError, KeyError, TypeError, duckdb.Error)
    try:
        # The local calendar can already establish today's session before the close.
        calendar = closing_update.plan(settings, now=now.replace(hour=23, minute=59))
        day = calendar["dates"][-1] if calendar["dates"] else None
    except errors:
        day = None
    if day is None:
        return dict(day=None, ready=False, pending=["交易日历待核"])
    if day == today and now.time() < time(20, 30):
        return dict(day=day, ready=False, pending=["未到盘后更新时间"])
    try:
        daily = audit_stock_day(settings, "daily", day)
    except errors:
        daily = {}
    expected = daily.get("expected") or 0
    finance = daily.get("finance", {})
    pending = []
    if expected <= 0 or daily.get("status") != "complete":
        pending.append("日线行情")
    if expected <= 0 or finance.get("status") != "complete" or finance.get("checked") != expected:
        pending.append("日线财务估值")
    for label, read in (("开盘竞价", lambda: expected > 0 and _auction_ready(settings, day, expected)),
                        ("1分钟线", lambda: expected > 0 and _minute_ready(settings, day, expected)),
                        ("龙虎榜", lambda: _lhb_ready(settings, day))):
        try:
            ok = read()
        except errors:
            ok = False
        if not ok:
            pending.append(label)
    return dict(day=day, ready=not pending, pending=pending, finance=finance)
