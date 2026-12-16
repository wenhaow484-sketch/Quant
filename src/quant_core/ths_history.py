"""Resume missing iFinD index data after the latest verified close. No minute dependencies."""
from collections import Counter
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
import json

import duckdb

from . import after_close_audit, closing_update, opening_auction
from . import ths_index_amounts as amounts, ths_index_job as quotes
from . import ths_index_members as members, ths_index_store as store
from .ifind_auction_job import CHINA, ServiceError
from .infra.hashing import fingerprint
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader, update_pointer, write_object
from .ths_history_budget import HistoryProvider, Limits, Paused, update_due
from .ths_index_provider import ThsIndexProvider
from .workbench_stock_coverage import audit_stock_day

KIND = "ths_history_v1"
OLD_END = "2019-12-31"
DEFAULT = ("quotes", "breadth", "members", "amounts")
GROUPS = (*DEFAULT, "index_members", "block_members", "breadth_recheck")
OPTIONS = (*GROUPS, *("early_" + name for name in GROUPS))
LABELS = dict(quotes="index_history", breadth="breadth_history", breadth_recheck="breadth_recheck", members="member_history",
              amounts="amount_history", index_members="index_member_history", block_members="block_member_history")
READ_ERRORS = (ValueError, KeyError, IndexError, TypeError, OSError, duckdb.Error)


def admission(settings, now):
    """Check local releases, never a stale 'ready' flag or a user-selected historical day."""
    now = now.astimezone(CHINA)
    result = dict(ready=False, day=None, pending=[])
    try:
        day = quotes.latest_closed_day(settings, now)
        result["day"] = day
        if day == now.date().isoformat() and now.time() < time(20, 30):
            return result | dict(pending=["before_evening_close"])
        if day != closing_update.plan(settings, now=now)["dates"][-1]:
            return result | dict(pending=["calendar_disagreement"])
    except READ_ERRORS:
        return result | dict(pending=["calendar"])
    for domain in ("daily", "opening_auction", "ths"):
        try:
            if domain == "ths":
                item = after_close_audit.index_check(settings, day)
                passed = item["ok"] and item["codes"] > 0
                result[domain] = item
            else:
                item = audit_stock_day(settings, domain, day)
                count = item["expected"]
                result[domain] = dict(expected=count, status=item["status"])
                passed = count > 0 and item["status"] == "complete"
                if domain == "daily":
                    finance = item.get("finance", {})
                    if finance.get("status") != "complete" or finance.get("checked") != count:
                        result["pending"].append("finance")
                else:
                    passed = passed and count == result.get("daily", {}).get("expected")
        except READ_ERRORS:
            passed = False
        if not passed:
            result["pending"].append(domain)
    return result | dict(ready=not result["pending"])


def _reserves(settings, gate):
    # The existing collectors already protect the THS close. Protect a full
    # additional auction via its two basic indicators if the primary channels fail.
    return dict(auction=gate["daily"]["expected"] * len(opening_auction.FIELDS),
                basic=members.daily_basic_reserve(settings),
                market=len({r["index_code"] for r in store.published_directory(settings)}) * len(store.QUOTE_FIELDS))


def latest(settings):
    pointer = settings.reports / KIND / "current.json"
    if not pointer.exists():
        return None
    ref = json.loads(pointer.read_bytes())
    item = PublicationReader(settings).json(ref)
    if item["kind"] != KIND:
        raise ValueError("invalid_ths_history_receipt")
    return item | dict(receipt=ref)


def status(settings):
    now = datetime.now(CHINA)
    gate = admission(settings, now)
    path = settings.state / store.KIND / "ifind_budget.json"
    ledger = json.loads(path.read_bytes()) if path.exists() else {}
    week = (now.date() - timedelta(days=now.weekday())).isoformat()
    return dict(day=gate["day"], admission=gate, latest=latest(settings), ledger_week=week,
                local_remaining={k: ledger.get(k) if ledger.get("week") == week else None for k in ("basic", "market")},
                live_remaining=None, weekly_reserve_fraction=0.2, domains=store.status(settings)["domains"],
                next_close_reserves=_reserves(settings, gate) if gate["ready"] else None)


def _scope(name, day):
    if name not in OPTIONS:
        raise ValueError("invalid_ths_history_scope")
    if name.startswith("early_"):
        return name[6:], quotes.MIN_DATE, OLD_END
    return name, quotes.MODERN_START, day


def _progress(settings, start, end):
    progress = members.interval_status(settings, start, end)
    coverage = quotes.coverage(settings, start, end)
    progress["quotes"] = coverage["total"] | dict(fields_missing=coverage["absent_fields_in_returned_rows"],
                                                 missing_by_code=[r for r in coverage["gaps"] if r["missing"]])
    pending, known = amounts._pending(settings, [start, end], members._catalog(settings, False), False)
    progress["amounts"] = dict(unrequested=len(pending), known_gaps=known,
                               missing=coverage["absent_fields_in_returned_rows"]["amount"])
    return progress


def plan(settings, *, only=None, **options):
    limits = Limits(**options).validate()
    report = status(settings)
    report.update(limits=asdict(limits), selected=[only] if only else list(DEFAULT), progress={})
    if report["day"] and report["domains"].get("directory"):
        for name in ([only] if only else ["quotes", "early_quotes"]):
            _, start, end = _scope(name, report["day"])
            progress = _progress(settings, start, end)
            if start == quotes.MIN_DATE:
                universe = members._catalog(settings, False)
                allowed = quotes._modern_eligible(settings, universe, report["day"])
                gaps = progress["quotes"]["missing_by_code"]
                progress["quotes"]["modern_prices_required"] = [r["index_code"] for r in gaps
                                                                  if r["index_code"] not in allowed]
            report["progress"][start] = progress
    return report


def _collect(settings, provider, day, group, start, end, auction, *, dedicated=False):
    # Every source checks its own immutable receipts under the existing
    # per-day/month lock. No retry flags, no replacement of accepted data.
    remaining = provider.limits.max_calls - provider.calls
    if remaining < 1:
        raise Paused("max_calls")
    if group == "quotes":
        check = quotes.coverage(settings, start, end)
        if not check["total"]["missing"]:
            return dict(status="published_with_gaps" if check["total"]["partial"] else "processed",
                        requests=0, readback=check["total"],
                        fields_missing_on_returned_dates=check["absent_fields_in_returned_rows"])
        return quotes.sync(settings, provider, start, end, max_requests=min(8, remaining), phase_through=day)
    if group == "breadth_recheck":
        return members.run_breadth(settings, provider, start, end, max_calls=remaining,
                                   queued_reserve=auction, recheck_only=True)
    if group == "breadth":
        progress = members.interval_status(settings, start, end)["breadth"]
        if not progress["unrequested"]:
            return dict(status="source_gaps" if progress["known_gaps"] else "complete",
                        calls=0, published=0, readback=progress)
        # An explicitly selected backlog can consume its bounded allowance.
        # A scheduled mixed run still leaves room for both membership kinds.
        return members.run_breadth(settings, provider, start, end,
                                   max_calls=remaining if dedicated else min(16, remaining),
                                   queued_reserve=auction)
    if group == "amounts":
        catalog = members._catalog(settings, False)
        if start == quotes.MIN_DATE:
            catalog = quotes._modern_eligible(settings, catalog, day)
        if not catalog:
            return dict(status="modern_coverage_required", calls=0)
        room = min(provider.limits.max_cells - sum(provider.charged.values()),
                   provider.limits.max_basic_cells - provider.charged["basic"])
        if room < 1:
            raise Paused("cell_limit")
        # The scheduled mixed update keeps its small allowance. A dedicated
        # amount-only pass may use its explicit run budget, still month-bounded.
        return amounts.run(settings, provider, start, end, codes=tuple(catalog),
                           max_cells=room if dedicated else min(2_000, room),
                           max_calls=remaining, queued_reserve=auction)
    kind = {"members": "both", "index_members": "index", "block_members": "block"}[group]
    # One catalogue scan for the original eight batches. Each list is still
    # rechecked under its day/kind lock, budgeted and committed separately.
    return members.run_members(settings, provider, start, end, kind=kind, max_calls=min(8 * 16, remaining),
                               queued_reserve=auction)


def _snapshot(settings):
    return {(item["domain"], item["request_key"]): item for item in store._refs(settings)}


def _diff(settings, before, after):
    changes = [dict(before=before.get(key), after=after.get(key)) for key in sorted(before.keys() | after.keys())
               if before.get(key) != after.get(key)]
    if not changes:
        return dict(changes=None, added_partitions={})
    # Both the previous refs (including absence) and new receipt IDs remain
    # available. No rollback deletes a file or rewrites an old release here.
    ref = write_object(settings, settings.reports / KIND / "changes", dict(
        before=fingerprint([before[k] for k in sorted(before)]),
        after=fingerprint([after[k] for k in sorted(after)]), changes=changes))
    added = Counter(c["after"]["domain"] for c in changes if c["before"] is None)
    return dict(changes=ref, added_partitions=dict(added))


def _save(settings, report, provider):
    folder = settings.reports / KIND
    report["budget"] = provider.summary()
    ref = write_object(settings, folder / "runs" / report["day"], report)
    update_pointer(folder / "current.json", ref)
    return report | dict(receipt=ref)


def _execute(settings, provider, report, selected):
    day = report["day"]
    before = _snapshot(settings)
    _save(settings, report, provider)
    for name in selected:
        group, start, end = _scope(name, day)
        label = ("early_" if start == quotes.MIN_DATE else "") + LABELS[group]
        calls, charged, unknown = provider.calls, provider.charged.copy(), provider.unknown
        try:
            provider.check_time()
            result = _collect(settings, provider, day, group, start, end, report["reserves"]["auction"],
                              dedicated=len(selected) == 1 and group in {"amounts", "breadth"})
        except Paused as exc:
            result = dict(status="checkpoint", reason=str(exc))
        except ServiceError as exc:
            result = dict(status="provider_paused", reason=exc.category, code=exc.code)
        except Exception as exc:
            result = dict(status="error", reason=type(exc).__name__)
        after = _snapshot(settings)
        result.update(interval=[start, end], business_calls=provider.calls - calls,
                      reserved_or_billed={k: provider.charged[k] - charged[k] for k in charged},
                      unconfirmed_calls=provider.unknown - unknown)
        report["stages"][label] = result | _diff(settings, before, after)
        before = after
        if provider.overrun:
            report.update(status="error", reason="upper_bound_exceeded")
        elif result["status"] in ("error", "quota_reserve", "provider_paused") or (
                result["status"] == "checkpoint" and result.get("reason")):
            report.update(status=result["status"], reason=result.get("reason") or result["status"])
        if report["status"] != "running":
            break
        _save(settings, report, provider)
    if report["status"] == "running":
        states = {s["status"] for s in report["stages"].values()}
        if states & {"batch_limit", "checkpoint"}:
            report["status"] = "checkpoint"
        elif states & {"source_gaps", "published_with_gaps", "modern_coverage_required"}:
            report["status"] = "published_with_gaps"
        else:
            report["status"] = "processed"
    report["finished"] = datetime.now(CHINA).isoformat()
    return _save(settings, report, provider)


def run_locked(settings, provider, day, *, origin_date: date | None = None, only=None, **options):
    """Caller already holds after_close.lock and has explicit write authorization."""
    limits = Limits(**options).validate()
    selected = [only] if only else DEFAULT
    if only is not None and only not in OPTIONS:
        raise ValueError("invalid_ths_history_scope")
    if origin_date is None:
        origin_date = datetime.now(CHINA).date()
    if type(origin_date) is not date:
        raise ValueError("invalid_history_origin_date")
    independent = day is None and provider is None
    with exclusive_file_lock(settings.state / "ths_indices_after_close.lock"):
        now = datetime.now(CHINA)
        if now.date() != origin_date:
            return dict(status="blocked", reason="day_changed", day=day, stages={})
        if independent and update_due(now, limits.max_seconds):
            return dict(status="blocked", reason="scheduled_update_due", stages={})
        gate = admission(settings, now)
        report = dict(kind=KIND, day=gate["day"], started=now.isoformat(), status="running",
                      admission=gate, stages={}, selected=list(selected))
        if not gate["ready"] or (day is not None and day != gate["day"]):
            return report | dict(status="blocked", reason="stale_day" if gate["ready"] else "daily_pending")
        report["reserves"] = _reserves(settings, gate)
        if provider is not None:
            return _execute(settings, HistoryProvider(provider, limits, now, gate["day"]), report, selected)
        with ThsIndexProvider() as actual:
            bounded = HistoryProvider(actual, limits, now, gate["day"], independent=independent)
            return _execute(settings, bounded, report, selected)


def run(settings, *, only=None, **options):
    """Independent CLI. Do not overlap either scheduled evening update."""
    limits = Limits(**options).validate()
    origin = datetime.now(CHINA)
    if update_due(origin, limits.max_seconds):
        return dict(status="blocked", reason="scheduled_update_due", stages={})
    with exclusive_file_lock(settings.state / "after_close.lock"):
        now = datetime.now(CHINA)
        if now.date() != origin.date():
            return dict(status="blocked", reason="day_changed", stages={})
        if update_due(now, limits.max_seconds):
            return dict(status="blocked", reason="scheduled_update_due", stages={})
        if now < origin or now - origin >= timedelta(seconds=limits.max_seconds):
            return dict(status="blocked", reason="deadline", stages={})
        return run_locked(settings, None, None, origin_date=origin.date(), only=only, **options)
