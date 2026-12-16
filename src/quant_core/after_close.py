"""One idempotent, calendar-driven close with independent retry and audit per domain."""
from datetime import datetime, time
from pathlib import Path
import re

from . import after_close_audit as audit, auction_after_close, closing_monthly, closing_selection, closing_update
from . import data_api, lhb_daily, minute_acceptance, minute_catalog, opening_auction, stock_names
from . import ths_history, ths_index_job as quotes
from .after_close_priority import MINUTE_INCREMENT, comparison_request_failed, history_admission
from .strategy_registry import closing_automation
from .ifind_auction_job import CHINA
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.publication import update_pointer, write_object
from .ths_index_provider import ThsIndexProvider

INCREMENT = "2026-12-01"
MINUTE_FROM = MINUTE_INCREMENT
HISTORY = "2020-01-01"


def safe_reason(error):
    category = getattr(error, "category", None)
    name = str(category or str(error).split(":")[0])
    if re.fullmatch(r"[a-z][a-z0-9_]{2,64}", name) and (category or "_" in name):
        return name
    return type(error).__name__


def checked(report, domain, day, action):
    try:
        return action()
    except Exception as error:
        report["issues"].append(audit.note(day, domain, safe_reason(error)))
        return None


def check_minutes(settings, report, day, expected, part, previous):
    if audit.minute_needs_retry(part) or comparison_request_failed(settings, part):
        outcome = minute_acceptance.strict_run(settings, day, day, 512, retry_failed=True)
        if outcome["interruption"]:
            report["issues"].append(audit.note(day, "minute_bars", outcome["interruption"]["category"]))
        part = next(iter(minute_catalog.partitions(settings, day, day)), None)
    if not part:
        return dict(ok=False, issues=[audit.note(day, "minute_bars", "未发布分钟线")])
    return audit.minute_check(settings, day, part, expected, previous)


def _put(report, day, domain, result):
    if result is not None:
        report["days"].setdefault(day, {})[domain] = result
        report["issues"].extend(result.get("issues", []))


def stocks(settings, report, task, old, now):
    latest = report["day"]
    checked(report, "daily", latest, lambda: closing_update.run(settings, through=task["through"]))
    release = closing_update.latest(settings) or {"days": {}}
    report["daily_release"] = release.get("release")
    report["signals"] = {}
    report["signals_auto_run"] = None
    if release["days"]:
        enabled = checked(report,"signals",latest,closing_automation)
        report["signals_auto_run"] = enabled
        if enabled:
            signals = checked(report, "signals", latest,
                              lambda: closing_selection.publish_pools(settings, through=latest, pool="both"))
            report["signals"] = {key: max(value["days"], default=None) for key, value in (signals or {}).items()}
            if len(report["signals"]) != 2 or set(report["signals"].values()) != {latest}:
                report["issues"].append(audit.note(latest, "signals", "双池榜单尚未齐备"))
        checked(report, "names", latest, lambda: stock_names.publish_names(settings))
    auction = checked(report, "opening_auction", latest, lambda: auction_after_close.run(settings, now=now))
    for day, reason in (auction or {}).get("failures", {}).items():
        report["issues"].append(audit.note(day, "opening_auction", reason))
    auctions = checked(report, "opening_auction", latest, lambda: opening_auction.releases(settings)) or {}
    parts = checked(report, "minute_bars", latest, lambda: minute_catalog.partitions(settings, MINUTE_FROM, latest))
    indexed = {part["day"]: part for part in parts or []}
    for day in reversed(task["dates"]):
        item = release["days"].get(day)
        if not item:
            report["issues"].append(audit.note(day, "daily", "日线未发布，依赖名单的任务等待"))
            continue
        previous = old.get("days", {}).get(day, {}) if day != latest else {}
        daily = checked(report, "daily", day, lambda: audit.stock_check(settings, day, "daily", item,
                                                                       previous.get("daily")))
        _put(report, day, "daily", daily)
        if day < MINUTE_FROM:
            continue
        if day in auctions:
            cached = previous.get("opening_auction") if previous.get("daily", {}).get("ref") == item["data"] else None
            _put(report, day, "opening_auction", checked(report, "opening_auction", day,
                 lambda: audit.stock_check(settings, day, "opening_auction", auctions[day], cached)))
        else:
            report["issues"].append(audit.note(day, "opening_auction", "未发布竞价"))
        if parts is not None:
            prior = previous.get("minute_bars") if previous.get("daily", {}).get("ref") == item["data"] else None
            _put(report, day, "minute_bars", checked(report, "minute_bars", day, lambda:
                 check_minutes(settings, report, day, item["summary"]["securities"], indexed.get(day), prior)))
        if day >= INCREMENT:
            result = checked(report, "lhb", day, lambda: lhb_daily.update_day(settings, day))
            if result:
                _put(report, day, "lhb", result | {"ok": result["state"] == "accepted"})


def _index_day(settings, provider, day, now, collect, report):
    try:
        result = audit.index_check(settings, day)
    except (ValueError, FileNotFoundError):
        result = {"ok": False}
    if not result["ok"]:
        run = collect(settings, provider, day, now, retry=True)
        for key, stage in run.get("stages", {}).items():
            if stage.get("status") in ("error", "provider_paused", "quota_reserve"):
                report["issues"].append(audit.note(day, key, stage.get("reason") or stage.get("type") or stage["status"]))
        result = audit.index_check(settings, day)
    elif day == now.date().isoformat():
        from .ths_index_continuity import compare_today
        checked(report, "alternate", day, lambda: compare_today(settings, day))
    return result


def _history(settings, provider, report, now):
    day = report["day"]
    # Both the standalone CLI and this caller own after_close.lock. Only one
    # implementation may decide whether to consume the shared iFinD budget.
    result = checked(report, "ths_history", day, lambda: ths_history.run_locked(
        settings, provider, day, origin_date=now.date()))
    if result is None:
        return
    report["backfill"].update(result["stages"])
    report["ths_history"] = {k: result[k] for k in ("status", "reason", "admission", "receipt", "budget")
                             if k in result}
    if result["status"] in {"blocked", "error", "quota_reserve", "provider_paused"}:
        report["issues"].append(audit.note(day, "ths_history", result.get("reason") or result["status"]))


def repair_missing_sessions(settings, report, *, eligible=None):
    """Recover absent early partitions only. Never relabel a frozen daily release or a placeholder."""
    from . import ifind_auction_job
    state = report["calendar"]
    restored = False
    for key in ("daily", "lhb", "opening_auction", "minute_bars"):
        absent = state.get(key, {}).get("absent", [])
        if key == "minute_bars":
            # The existing native-minute worker owns this range and its writer lock.
            absent = [d for d in absent if d >= MINUTE_FROM]
        if not absent:
            continue
        allowed = eligible is None or key in eligible
        if allowed and key == "lhb":
            for day in sorted((d for d in absent if d < INCREMENT), reverse=True)[:4]:
                result = checked(report, key, day, lambda: lhb_daily.update_day(settings, day))
                if result and result["state"] == "accepted":
                    absent = [d for d in absent if d != day]
                    restored = True
        if allowed and key == "opening_auction":
            older = [d for d in absent if d < INCREMENT]
            if older:
                day = max(older)
                # An expired data window may still be restored from exact, saved receipts.
                result = checked(report, key, day, lambda: ifind_auction_job.run(settings, day, day, max_days=1))
                if result and result.get("added"):
                    absent = [d for d in absent if d != day]
                    restored = True
        if absent:
            reason = "历史日线需恢复原版本" if key == "daily" else "仍缺交易日分区"
            report["issues"].append(audit.note(max(absent), key, reason, count=len(absent)))
    return restored


def indices(settings, report, task, now, collect, backfill):
    latest = report["day"]
    with ThsIndexProvider() as provider:
        for day in reversed(task["dates"]):
            if day < INCREMENT:
                break
            _put(report, day, "ths", checked(report, "ths", day, lambda:
                 _index_day(settings, provider, day, now, collect, report)))
        today = report["days"].get(latest, {})
        if backfill and today.get("ths", {}).get("ok") is True:
            _history(settings, provider, report, now)


def _month(settings, task, report):
    passed = {day for day, checks in report["days"].items() if checks.get("daily", {}).get("ok")}
    result = closing_monthly.publish(settings, task, passed)
    for period, dates in result["pending"].items():
        report["issues"].append(audit.note(period, "monthly", "等待日线和财务核验", count=len(dates)))
    return {period: {k: row[k] for k in ("rows", "through", "price_mismatches", "labels", "data")}
            for period, row in closing_monthly.latest(settings).items()}


def save_report(settings, report):
    folder = settings.reports / audit.KIND
    day = report["day"]
    ref = write_object(settings, folder / "runs" / day, report)
    (folder / "days").mkdir(parents=True, exist_ok=True)
    update_pointer(folder / "days" / (day + ".json"), ref)
    update_pointer(folder / "current.json", ref)
    return audit.latest(settings)


def run(settings, collect, *, backfill=True):
    with exclusive_file_lock(settings.state / "after_close.lock", timeout=30):
        now = datetime.now(CHINA)
        if now.time() < time(20, 30) and quotes.trading_days(settings, now.date().isoformat(), now.date().isoformat()):
            raise ValueError("before_evening_close")
        task = closing_update.plan(settings, now=now, write_calendar=True)
        day = task["dates"][-1]
        producer = sha256(Path(audit.__file__))
        report = dict(kind=audit.KIND, day=day, started=now.isoformat(), issues=[], days={}, backfill={},
                      producer=producer, calendars=task["calendars"])
        old = checked(report, "audit", day, lambda: audit.latest(settings)) or {}
        if old.get("producer") != producer:
            old = {}
        checked(report, "stocks", day, lambda: stocks(settings, report, task, old, now))
        report["admission"] = checked(report, "admission", day, lambda: history_admission(settings)) or {}
        checked(report, "ths", day, lambda: indices(settings, report, task, now, collect, backfill))
        report["months"] = checked(report, "monthly", day, lambda: _month(settings, task, report)) or {}
        report["calendar"] = checked(report, "calendar", day, lambda: audit.calendar_gaps(settings, now)) or {}
        latest = report["days"].get(day, {})
        eligible = {key for key in ("opening_auction", "lhb") if latest.get(key, {}).get("ok") is True
                    and latest.get("daily", {}).get("ok") is True}
        if checked(report, "history", day, lambda: repair_missing_sessions(settings, report, eligible=eligible)):
            report["calendar"] = checked(report, "calendar", day, lambda: audit.calendar_gaps(settings, now)) or {}
        for key, item in report["calendar"].items():
            for month in item["unknown"]:
                report["issues"].append(audit.note(month, key, "月份日历或发布凭据无法核对"))
        report["history"] = checked(report, "history", day, lambda: audit.history_exceptions(settings, day))
        report["membership"] = checked(report, "ths", day, lambda: data_api.ths_index_interval_status(settings, HISTORY, day))
        report["quotes"] = checked(report, "indices", day,
                                   lambda: data_api.ths_index_quote_coverage(settings, HISTORY, day)["total"])
        report["alternate"] = checked(report, "alternate", day, lambda: data_api.ths_index_continuity(settings))
        report["finished"] = datetime.now(CHINA).isoformat()
        return save_report(settings, report)
