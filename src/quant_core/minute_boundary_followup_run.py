"""Separate local reanalysis with a hard two-request allowlist. Never append to a Q042 directory."""

from contextlib import ExitStack
from datetime import datetime
import json
import re
from time import monotonic

from . import minute_boundary_followup as review, minute_boundary_run as legacy
from .config import within_root
from .ifind_auction_job import CHINA, ServiceError
from .infra.artifacts import file_reference, json_new, utc_now
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader, write_object
from .minute_replay_rules import for_receipt
from .ths_history_budget import HistoryProvider, Limits, Paused, update_due


def _target(settings, task):
    if (task["day"], task["code"], task["upper"]) not in review.REMAINING:
        raise ValueError("forbidden_boundary_window")
    return review.folder(settings, "requests/" + task["day"] + "/" + task["code"])


def _duplicate(settings, task):
    return review.store.request_dir(settings, task).exists() or review.store.duplicate(settings, task)


def _evaluate(data, task, raw):
    if "failure" in raw:
        return dict(status="service_failure", reason=raw["failure"])
    try:
        return review.assess(task, legacy._case(data, task), raw["result"])
    except (ValueError, TypeError, IndexError, KeyError, ArithmeticError) as exc:
        reason = str(exc) if type(exc) is ValueError and re.fullmatch("[a-z_]+", str(exc)) else "invalid_snapshot"
        return dict(status="invalid_snapshot", reason=reason)


def _for_replay(data, digest):
    replay = data["replay"]
    if "rules" not in replay:
        return data
    return data | {"replay": replay | {"rules": for_receipt(replay["rules"], digest)}}


def _read(settings, data, reader, refs, ref):
    task = data["pending"][len(refs)]
    target = _target(settings, task)
    raw = reader.json(ref)
    if (reader.file(ref) != target / "replies" / (ref["sha256"] + ".json")
            or reader.file(raw["attempt"]) != target / "attempt.json"):
        raise ValueError("wrong_followup_receipt_path")
    marker = reader.json(raw["attempt"])
    bound = _for_replay(data, ref["sha256"])
    if marker["request"] != task or marker["plan_sha256"] != review.digest(bound, refs):
        raise ValueError("unbound_followup_request")
    decision = _evaluate(data, task, raw)
    return dict(request=task, receipt=ref, sources=legacy._case(data, task)["sources"], decision=decision,
                stop=decision["status"] in ("service_failure", "invalid_snapshot"))


def _inventory(settings, data):
    reader = PublicationReader(settings)
    refs, records = [], []
    blocked = None if data["replay"]["enabled"] else "first_reanalysis_not_supported"
    for task in data["pending"]:
        target = _target(settings, task)
        if not target.exists():
            break
        point = target / "confirmed.json"
        if not point.is_file():
            blocked = "unconfirmed_attempt"
            break
        ref = json.loads(point.read_bytes())
        record = _read(settings, data, reader, refs, ref)
        records.append(record)
        refs.append(ref)
        if record["stop"]:
            blocked = "unusable_response"
            break
    reader.confirm_unchanged()
    pending = data["pending"][len(refs):]
    if any(_target(settings, t).exists() or _duplicate(settings, t) for t in pending):
        blocked = blocked or "duplicate_request"
    return refs, records, blocked


def _summary(data, records):
    replay = data["replay"]
    old = replay["prior_summary"]
    stats = legacy._stats([dict(decision=replay["reanalysis"]), *records])
    for key in ("securities", "episodes", "supports_ifind", "supports_panda", "uncertain", "confirmed_rejoins",
                "exact_label_flags"):
        stats[key] += old[key]
    decision = replay["reanalysis"]
    return dict(summary=stats, old_rejection=replay["old_rejection"], original_charge=decision["original_charged_cells"],
                prefix_count=len(decision["blank_prefix"]), first_trade_snapshot=decision["first_trade_snapshot"],
                window_19_support=decision["first_boundary"], window_19_rejoins=decision["rejoined"],
                enabled=replay["enabled"], research_ready=False, replaces_minutes=False)


def _prepare(settings, data, refs, records, blocked, max_steps):
    now = datetime.now(CHINA)
    gate = legacy.history.admission(settings, now)
    reserve = legacy.history._reserves(settings, gate) if gate["ready"] else None
    if not gate["ready"] or gate["day"] < max(t["day"] for t in data["pending"]):
        blocked = blocked or "daily_pending"
    elif update_due(now, legacy.SECONDS):
        blocked = blocked or "scheduled_update_due"
    selected = [] if blocked else data["pending"][len(refs):len(refs) + max_steps]
    return _summary(data, records) | dict(
        status="plan", parent_sha256=review.PARENT, plan_sha256=review.digest(data, refs),
        selected=selected, blocked_by=blocked, estimated=review.boundary.describe(selected),
        close_day=gate["day"], reserves=reserve, weekly_reserve_fraction=.2, max_seconds=legacy.SECONDS,
    )


def _one(settings, provider, data, task, refs, reserve):
    target = _target(settings, task)
    if not data["replay"]["enabled"] or task != data["pending"][len(refs)] or target.exists() or _duplicate(settings, task):
        raise Paused("forbidden_or_attempted")
    reply = {}

    def fetch():
        provider.check_time()
        marker = target / "attempt.json"
        json_new(marker, dict(request=task, started_at=utc_now(), plan_sha256=review.digest(data, refs)))
        attempt = file_reference(settings, marker)
        try:
            raw = dict(result=provider.client.request(task["endpoint"], task["query"]))
        except ServiceError as exc:
            raw = dict(failure=exc.category, code=exc.code if type(exc.code) is int else None)
        reply.update(write_object(settings, within_root(target, "replies"),
                                  dict(attempt=attempt, received=utc_now(), **raw)))
        return raw.get("result", {})

    try:
        legacy.budgeted_request(settings, provider, "market", task["upper"], fetch, queued_reserve=reserve)
    except ValueError as exc:
        if not reply:
            raise Paused("quota_reserve" if str(exc).startswith("quota_reserve") else "invalid_billing") from None
    reader = PublicationReader(settings)
    record = _read(settings, data, reader, refs, reply)
    if (provider.unknown or provider.overrun) and not record["stop"]:
        raise ValueError("unexpected_snapshot_billing")
    reader.confirm_unchanged()
    json_new(target / "confirmed.json", reply)
    return record, reply


def _collect(settings, data, plan, refs, records, origin, started):
    tasks = plan["selected"]
    cells = plan["estimated"]["market_cells"]
    limits = Limits(max_calls=len(tasks), max_market_cells=cells, max_cells=cells, max_basic_cells=1,
                    max_seconds=legacy.SECONDS).validate()
    client = legacy._Client(tasks)
    provider = HistoryProvider(legacy.ThsIndexProvider(client), limits, origin, plan["close_day"], independent=True)
    provider.deadline = started + legacy.SECONDS
    client.http = legacy.controls._MeteredSession(client.http, provider, 4 * len(tasks))
    stop = None
    try:
        for task in tasks:
            provider.check_time()
            row, ref = _one(settings, provider, data, task, refs, plan["reserves"]["market"])
            records.append(row)
            refs.append(ref)
            if row["stop"]:
                stop = row["decision"]["status"]
                break
    except Paused as exc:
        stop = str(exc)
    except ServiceError as exc:
        stop = exc.category
    finally:
        client.http.close()
    return stop, provider.summary() | dict(http_calls=client.http.calls)


def run(settings, *, write=False, publish_only=False, plan_sha256=None, max_steps=1):
    if type(write) is not bool or type(publish_only) is not bool or type(max_steps) is not int or max_steps not in (1, 2):
        raise ValueError("invalid_followup_options")
    if not write:
        if publish_only or plan_sha256 is not None:
            raise ValueError("unexpected_plan_options")
        data = review.source(settings)
        return _prepare(settings, data, *_inventory(settings, data), max_steps)
    if not re.fullmatch("[a-f0-9]{64}", plan_sha256 or ""):
        raise ValueError("followup_requires_plan")
    origin, started = datetime.now(CHINA), monotonic()
    if not publish_only and update_due(origin, legacy.SECONDS):
        return dict(status="blocked", reason="scheduled_update_due")
    with ExitStack() as stack:
        if not publish_only:
            for name in ("after_close.lock", "ths_indices_after_close.lock", "minute_crosscheck.lock",
                         "minute_intraday.lock", "minute_snapshot_review.lock", "minute_boundary.lock"):
                stack.enter_context(exclusive_file_lock(within_root(settings.state, name)))
        stack.enter_context(exclusive_file_lock(within_root(settings.state, "minute_boundary_followup.lock")))
        data = review.source(settings)
        refs, records, blocked = _inventory(settings, data)
        if review.digest(data, refs) != plan_sha256:
            return dict(status="blocked", reason="stale_plan")
        budget = None
        if not publish_only:
            plan = _prepare(settings, data, refs, records, blocked, max_steps)
            if not plan["selected"]:
                return dict(status="blocked", reason=plan["blocked_by"] or "exhausted")
            blocked, budget = _collect(settings, data, plan, refs, records, origin, started)
        result = _summary(data, records) | dict(
            status="published" if publish_only else "blocked" if blocked else "processed" if len(refs) == 2 else "checkpoint",
            reason=blocked, budget=budget, next_plan_sha256=review.digest(data, refs) if not blocked and len(refs) < 2 else None)
        document = result | dict(replay=data["replay"], followups=records)
        ref = write_object(settings, review.folder(settings, "runs"), document)
        if PublicationReader(settings).json(ref) != document:
            raise ValueError("followup_readback_failed")
        return result | dict(receipt=ref)


def verify(settings, receipt_sha256):
    if not re.fullmatch("[a-f0-9]{64}", receipt_sha256):
        raise ValueError("invalid_followup_digest")
    data = _for_replay(review.source(settings), receipt_sha256)
    reader = PublicationReader(settings)
    path = review.folder(settings, "runs/" + receipt_sha256 + ".json")
    ref = dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=receipt_sha256)
    saved = reader.json(ref)
    if saved["replay"] != data["replay"] or len(saved["followups"]) > 2:
        raise ValueError("changed_legacy_reanalysis")
    refs, records = [], []
    for row in saved["followups"]:
        if not data["replay"]["enabled"] or (records and records[-1]["stop"]):
            raise ValueError("followed_blocked_window")
        if _read(settings, data, reader, refs, row["receipt"]) != row:
            raise ValueError("followup_replay_mismatch")
        refs.append(row["receipt"])
        records.append(row)
    summary = _summary(data, records)
    if any(saved[k] != v for k, v in summary.items()):
        raise ValueError("changed_followup_summary")
    reader.confirm_unchanged()
    return summary | dict(status="verified", receipt=ref, followup_count=len(refs), reason=saved["reason"])
