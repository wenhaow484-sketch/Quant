"""Reconcile fixed large amount gaps against a second historical feed. No production pointer."""

from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
import re

from . import minute_large_gaps_source as source, minute_unit_review as review, ths_history
from .config import within_root
from .infra.artifacts import utc_now, file_reference
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader, write_object

requests = review.requests
FOLDER = source.src.KIND + "/large_gaps_v1/runs"
CONTRACT = "minute-large-gaps-v1"


def _rules():
    paths = [
        __file__,
        source.__file__,
        requests.__file__,
        requests.controls.__file__,
        review.__file__,
        review.checks.__file__,
        source.src.__file__,
        source.hf.__file__,
        source.opening.__file__,
    ]
    return {Path(p).name: sha256(p) for p in paths}


def _data(settings):
    reader = PublicationReader(settings)
    rules = _rules()
    rows, batches = source.load(reader)
    inputs = dict(
        contract=CONTRACT,
        parent=source.PARENT,
        rules=rules,
        rows_sha256=fingerprint(rows),
        requests_sha256=fingerprint(batches),
        min_fen=source.MIN_FEN,
        order="latest_first",
    )
    return dict(reader=reader, rows=rows, batches=batches, inputs=inputs)


def _check(data):
    data["reader"].confirm_unchanged()
    if data["inputs"]["rules"] != _rules():
        raise ValueError("large_gap_implementation_changed")


def _overlap(settings, reader, pending):
    # Check partial overlaps with different code batches in the shared historical request log.
    requested = {t["day"]: t for t in pending}
    for marker in requests.source.root(settings, "requests").glob("*/attempt.json"):
        ref = file_reference(settings, marker)
        task = reader.json(ref)["task"]
        if task["day"] in requested and requests._duplicate(
            requested[task["day"]], task["endpoint"], task["query"]
        ):
            return True
    return False


def _selection(tasks, earlier):
    # Only one security-day on the first call. One immutable day batch per subsequent task.
    return tasks[:1] if not earlier else tasks[earlier:]


def _plan(settings, data):
    links, known, pending, blocked = requests.inventory(settings, data)
    tasks = [b[0] for b in data["batches"]]
    if pending and not blocked and _overlap(settings, data["reader"], pending):
        blocked = "overlapping_review_request"
    now = datetime.now(requests.CHINA)
    gate = ths_history.admission(settings, now)
    reserves = ths_history._reserves(settings, gate) if gate["ready"] else None
    if pending and (not gate["ready"] or gate["day"] < tasks[0]["day"]):
        blocked = blocked or "closing_pending"
    if pending and requests.update_due(now, requests.SECONDS):
        blocked = blocked or "scheduled_update_due"
    if links:
        sample = source.audit(data["rows"][:1], data["batches"][:1], known)["summary"]
        if not sample["active"] or not sample["volume_equal"]:
            blocked = blocked or "pilot_not_comparable"
    chosen = [] if blocked else _selection(tasks, len(links))
    plan = dict(
        input_hash=fingerprint(data["inputs"]),
        selected=chosen,
        links=links,
        upper=requests.controls._cost([[t] for t in chosen]),
        reserves=reserves,
        close_day=gate["day"],
        blocked_by=blocked,
    )
    return plan, known


def _meter(plan, fresh, actual):
    if not plan["selected"]:
        return not fresh and actual is None
    upper = plan["upper"]
    return (
        len(fresh) == actual["calls"] == actual["quota_checks"] == upper["business_calls"]
        and actual["unknown_billing_calls"] == 0
        and actual["upper_bound_exceeded"] is False
        and 0 < actual["http_calls"] <= upper["http_upper"]
        and actual["charged_or_reserved"].get("basic", 0) == 0
        and actual["charged_or_reserved"]["market"] == sum(v["charged"] for v in fresh) <= upper["market"]
    )


def _publish(settings, data, plan):
    _check(data)
    stop, actual = requests.collect(settings, data, plan) if plan["selected"] else (None, None)
    links, known, pending, blocked = requests.inventory(settings, data)
    audit = source.audit(data["rows"], data["batches"], known)
    reason = blocked or stop
    if not reason and not _meter(plan, links[len(plan["links"]) :], actual):
        reason = "large_gap_meter_mismatch"
    if links and not all(audit["rows"][0]["external"][k] for k in ("active", "volume_equal")):
        reason = reason or "pilot_not_comparable"
    status = "blocked" if reason else "checkpoint" if pending else "processed"
    doc = dict(
        inputs=data["inputs"],
        plan=plan,
        plan_sha256=fingerprint(plan),
        links=links,
        **audit,
        reason=reason,
        status=status,
        actual=actual,
        finished_at=utc_now(),
        **source.FLAGS,
    )
    _check(data)
    ref = write_object(settings, within_root(settings.reports, FOLDER), doc)
    if data["reader"].json(ref) != doc:
        raise ValueError("large_gap_readback_failed")
    return dict(status=status, summary=doc["summary"], receipt=ref, reason=reason, actual=actual)


def run(settings, *, write=False, plan_sha256=None):
    if (
        type(write) is not bool
        or write != (plan_sha256 is not None)
        or (write and not re.fullmatch("[a-f0-9]{64}", plan_sha256 or ""))
    ):
        raise ValueError("large_gap_explicit_consent_required")
    with ExitStack() as stack:
        if write:
            for name in review.LOCKS:
                stack.enter_context(exclusive_file_lock(within_root(settings.state, name)))
        data = _data(settings)
        plan, known = _plan(settings, data)
        digest = fingerprint(plan)
        if not write:
            audit = source.audit(data["rows"], data["batches"], known)
            _check(data)
            return dict(
                status="blocked" if plan["blocked_by"] else "planned",
                plan_sha256=digest,
                upper=plan["upper"],
                summary=audit["summary"],
                reason=plan["blocked_by"],
            )
        if plan["blocked_by"] or digest != plan_sha256:
            return dict(status="blocked", reason=plan["blocked_by"] or "stale_large_gap_plan")
        return _publish(settings, data, plan)


def verify(settings, digest):
    if not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("invalid_large_gap_digest")
    ref = dict(path="reports/" + FOLDER + "/" + digest + ".json", sha256=digest)
    data = _data(settings)
    reader = data["reader"]
    obj = reader.json(ref)
    plan = obj["plan"]
    links, known, pending, _ = requests.inventory(settings, data, pinned=obj["links"])
    result = source.audit(data["rows"], data["batches"], known)
    earlier = len(plan["links"])
    tasks = [b[0] for b in data["batches"]]
    selected = _selection(tasks, earlier)
    expected = "blocked" if obj["reason"] else "checkpoint" if pending else "processed"
    pilot = result["rows"][0]["external"]
    if (
        obj["inputs"] != data["inputs"]
        or plan["input_hash"] != fingerprint(obj["inputs"])
        or plan["blocked_by"]
        or obj["plan_sha256"] != fingerprint(plan)
        or obj["links"] != links
        or plan["links"] != links[:earlier]
        or plan["selected"] != selected
        or plan["upper"] != requests.controls._cost([[t] for t in selected])
        or len(links) > earlier + len(selected)
        or obj["status"] != expected
        or any(reader.json(item["attempt"])["plan_sha256"] != obj["plan_sha256"] for item in links[earlier:])
        or any(obj[k] != v or type(obj[k]) is not type(v) for k, v in source.FLAGS.items())
        or (expected != "blocked" and not _meter(plan, links[earlier:], obj["actual"]))
        or (expected != "blocked" and (not pilot or not pilot["active"] or not pilot["volume_equal"]))
        or fingerprint(result) != fingerprint(dict(rows=obj["rows"], summary=obj["summary"]))
    ):
        raise ValueError("large_gap_replay_changed")
    _check(data)
    return dict(status="verified", original_status=expected, receipt=ref, summary=obj["summary"])
