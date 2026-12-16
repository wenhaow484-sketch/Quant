"""Local, read-only admission of historical transfers after the evening publications."""
from collections import Counter
from datetime import datetime, time, timedelta
import json

import duckdb

from . import closing_update, data_api, lhb_daily, minute_catalog
from .infra.publication import PublicationReader
from .minute_acceptance import inspect_day, inspect_publication, summary_issues
from .minute_readback import verify_files
from .minute_release_policy import compatible_quality
from .minute_source import KIND, METHODS, build_plan, day_reference
from .request_control import BILLING_TIMEZONE
from .workbench_stock_coverage import audit_stock_day

ERRORS = (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, duckdb.Error)
MINUTE_INCREMENT = "2026-11-30"


def _due_calendar(settings, now):
    # Read the full signed exchange calendar, including holidays. Never infer a
    # session by subtracting a weekday or by looking at the last published file.
    task = closing_update.plan(settings, now=now.replace(hour=23, minute=59))
    today = now.date().isoformat()
    dates = task["dates"]
    if not dates or dates != sorted(set(dates)) or dates[-1] > today:
        raise ValueError("invalid_exchange_calendar")
    due = [d for d in dates if d < today or now.time() >= time(20, 30)]
    if not due:
        raise ValueError("no_due_session")
    return task, due, today == dates[-1]


def latest_due_day(settings, now=None):
    now = (now or datetime.now(BILLING_TIMEZONE)).astimezone(BILLING_TIMEZONE)
    try:
        return _due_calendar(settings, now)[1][-1]
    except ERRORS:
        return None


def _received_minutes(settings, day, expected):
    """Only a verified native receipt with a quarantined *price* issue may pass.

    A transfer permit never changes acceptance, coverage or any research input.
    """
    part, = minute_catalog.partitions(settings, day, day)
    source = build_plan(settings, day, day)["days"][day]
    roster = day_reference(settings, day, source)
    reader = PublicationReader(settings)
    manifest = reader.json(part["ref"])
    inputs = manifest["inputs"]
    if (len(roster) != expected or roster.stock_code.duplicated().any() or inputs["source"] != source
            or not compatible_quality(manifest) or any(inputs["failed"].values())):
        raise ValueError("increment_source_or_roster_mismatch")
    result = inspect_publication(settings, day, roster, part)
    if result.get("issues") or set(result["adjustments"]) != set(METHODS):
        raise ValueError("increment_source_unconfirmed")
    frame = data_api.read_pinned_parquet(reader.file(manifest["files"]["coverage"]))
    signed = roster.set_index("stock_code")
    isolated = 0
    for adj in METHODS:
        item = result["adjustments"][adj]
        n = item["issues"].get("daily_price_difference", 0)
        allowed = {"daily_price_difference": n, "unresolved_stock_rows": n} if n else {}
        if (item["issues"] != allowed or item["accepted"] + item["suspended"] + n != expected
                or manifest["statistics"][adj]["unmatched_rows"] != 0):
            raise ValueError("minute_increment_incomplete")
        conflicts = frame.loc[frame.adjustment.eq(adj) & frame.status.eq("daily_price_difference")].set_index("stock_code")
        match = signed.loc[conflicts.index]
        safe = (conflicts.n.eq(240) & conflicts.n_times.eq(240) & conflicts.batch_ok.eq(True)
                & conflicts.session_ok.eq(True) & conflicts.value_ok.eq(True) & conflicts.direct_ok.eq(True)
                & conflicts.security_id.eq(match.security_id) & conflicts.is_suspended.eq(False)
                & match.is_suspended.eq(False) & conflicts.request_failed.eq(False)
                & conflicts.invalid_schema.eq(False) & conflicts.identity_warning.eq(False))
        if adj == "plain":
            safe &= conflicts.shares_verified.eq(True) & conflicts.cny_verified.eq(True)
        if len(conflicts) != n or not safe.fillna(False).all():
            raise ValueError("unverified_price_isolation")
        requested = Counter()
        for ref in inputs["raw"][adj]:
            receipt = reader.json(ref)
            requested.update(receipt["params"]["symbol"])
            reader.file(receipt["data"])
            reader.file(receipt["wire"])
        if requested != Counter(roster.stock_code):
            raise ValueError("incomplete_request_membership")
        isolated += n
    if isolated:
        # inspect_publication already reads back accepted rows on a clean day.
        with duckdb.connect(config={"threads": 2}) as db:
            verify_files(db, reader, manifest)
    elif not result["complete"]:
        raise ValueError("missing_minute_acceptance")
    if minute_catalog.partitions(settings, day, day) != [part]:
        raise ValueError("increment_changed_during_check")
    return isolated, part["version"]


def comparison_request_failed(settings, part):
    """A provider's missing field is not evidence of a failed business request."""
    day = part["day"]
    pointer = settings.reports / KIND / "jobs" / f"{day}_{day}_b512" / "days" / (day + ".json")
    if not pointer.is_file():
        return False
    saved = json.loads(pointer.read_bytes())
    return saved["publication"] == part["ref"] and bool(saved.get("daily_comparison_failed"))


def _increment_pending(settings, part):
    stats = part["statistics"]
    expected = stats["plain"]["expected"]
    if set(stats) != set(METHODS) or comparison_request_failed(settings, part):
        return True
    for adj, item in stats.items():
        issues = summary_issues(item, expected, adj)
        if set(issues) - {"daily_price_difference"} or item["unmatched_rows"]:
            return True
    return False


def minute_transfer_admission(settings, now=None):
    """Local check for a history reader. The five-domain quality gate stays strict."""
    now = (now or datetime.now(BILLING_TIMEZONE)).astimezone(BILLING_TIMEZONE)
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    check = dict(day=None, ready=False, pending=[], isolated=0, checked_at=now.isoformat(), until=None)
    try:
        task, due, trading = _due_calendar(settings, now)
    except ERRORS:
        return check | dict(pending=["交易日历待核"])
    day = due[-1]
    check["day"] = day
    until = midnight
    if trading:
        for hour in (20, 22):
            start = now.replace(hour=hour, minute=20, second=0, microsecond=0)
            if start <= now < start + timedelta(minutes=20):
                return check | dict(pending=["预留盘后更新窗口"])
            if now < start:
                until = min(until, start)
    check["until"] = until.isoformat()
    try:
        recent = [d for d in due if d >= MINUTE_INCREMENT]
        indexed = minute_catalog.partitions(settings, MINUTE_INCREMENT, day)
        missed = sorted(set(recent) - {p["day"] for p in indexed})
        missing_daily = sorted(set(task["new"]).intersection(due))
        check.update(missed_minute=missed, missed_daily=missing_daily)
        if missed or missing_daily:
            return check | dict(pending=["缺少已到期的日线或分钟增量"])
        failed = sorted(p["day"] for p in indexed if p["day"] in recent and p["day"] != day
                        and _increment_pending(settings, p))
        current = next((p for p in indexed if p["day"] == day), None)
        if current is None or comparison_request_failed(settings, current):
            failed.append(day)
        if failed:
            return check | dict(pending=["已登记的分钟增量仍需补证"], incomplete_minutes=failed)
        daily = audit_stock_day(settings, "daily", day)
        if daily.get("status") != "complete" or daily.get("expected", 0) <= 0:
            return check | dict(pending=["日线行情"])
        isolated, version = _received_minutes(settings, day, daily["expected"])
    except ERRORS as exc:
        return check | dict(pending=["分钟增量凭证待核"], error_type=type(exc).__name__)
    return check | dict(ready=True, isolated=isolated, version=version)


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
