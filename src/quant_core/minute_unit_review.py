"""Immutable numeric diagnostics of ordinary native values. Never restore units or promote the source."""

from contextlib import ExitStack
from pathlib import Path
import re

from . import minute_unit_review_sources as source, minute_unit_review_requests as requests
from . import minute_unit_review_checks as checks, minute_crosscheck as daily, minute_intraday as minute
from .config import within_root
from .infra.artifacts import utc_now, file_reference
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import write_object
from .minute_replay_rules import for_receipt

CONTRACT = "minute-unit-review-v1"
LOCKS = (
    "after_close.lock",
    "ths_indices_after_close.lock",
    "minute_crosscheck.lock",
    "minute_intraday.lock",
    "minute_snapshot_review.lock",
    "minute_unit_review.lock",
)


def _rules():
    paths = [
        Path(p)
        for p in (
            __file__,
            source.__file__,
            checks.__file__,
            requests.__file__,
            daily.__file__,
            minute.__file__,
            requests.controls.__file__,
            source.minute_opening.__file__,
        )
    ]
    return {p.name: sha256(p) for p in paths}


def _load(settings):
    rules = _rules()
    data = source.load(settings)
    data["inputs"].update(contract=CONTRACT, rules=rules)
    data["controls"] = {
        ep: checks.validate(data["reader"], e["task"], e["receipt"])
        for ep, e in data["archive"].items()
        if ep in (daily.BASIC, minute.ENDPOINT)
    }
    return data


def _confirm(data, *, receipt=None):
    data["reader"].confirm_unchanged()
    if data["inputs"]["rules"] != for_receipt(_rules(), receipt):
        raise ValueError("unit_review_rules_changed")


def _review(settings, data, known, *, write=False, pinned=None):
    reader = data["reader"]
    links, rows = [], []
    for index, group in enumerate(data["batches"]):
        batch = checks.batch(data, group, known)
        rows.extend(batch)
        if not write and pinned is None:
            continue
        proof = dict(inputs_sha256=fingerprint(data["inputs"]), batch=group, rows=batch, **source.FLAGS)
        folder = source.root(settings, "comparisons")
        ref = write_object(settings, folder, proof) if write else pinned[index]
        if reader.file(ref) != folder / (ref["sha256"] + ".json") or fingerprint(
            reader.json(ref)
        ) != fingerprint(proof):
            raise ValueError("unit_review_comparison_mismatch")
        links.append(ref)
    if pinned is not None and links != pinned:
        raise ValueError("unit_review_changed_group_scope")
    counts = checks.summary(rows)
    counts["by_day"] = {day: checks.summary([r for r in rows if r["day"] == day]) for day in data["groups"]}
    return links, counts


def _brief(plan, summary):
    return dict(
        source_sha256=plan["input_hash"],
        pilot=plan["pilot"],
        blocked_by=plan["blocked_by"],
        remaining=plan["remaining"],
        scheduled_upper=plan["upper"],
        scheduled_days=list(dict.fromkeys(t["day"] for t in plan["selected"])),
        first_task=plan["selected"][0] if plan["selected"] else None,
        reuse_codes=[source.REUSED[1]],
        weekly_reserve_fraction=0.20,
        queued_reserves=plan["reserves"],
        summary=summary,
        **source.FLAGS,
    )


def _held(settings, data, task):
    folder = requests.folder(settings, task)
    files = [folder / "attempt.json", *sorted((folder / "receipts").glob("*.json"))]
    refs = [file_reference(settings, path) for path in files if path.is_file()]
    for ref in refs:
        data["reader"].file(ref)
    return refs


def _execute(settings, data, write, plan_sha256):
    plan, known = requests.prepare(settings, data)
    digest = fingerprint(plan)
    if not write:
        _, summary = _review(settings, data, known)
        _confirm(data)
        return _brief(plan, summary) | dict(status="plan", plan_sha256=None if plan["blocked_by"] else digest)
    if digest != plan_sha256 or plan["blocked_by"]:
        return dict(status="blocked", reason=plan["blocked_by"] or "stale_unit_review_plan")
    _confirm(data)
    reason = actual = None
    if plan["selected"]:
        reason, actual = requests.collect(settings, data, plan)
    links, known, pending, blocked = requests.inventory(settings, data)
    groups, summary = _review(settings, data, known, write=True)
    pilot = requests.pilot(data, known)
    if pilot == "unresolved":
        blocked = blocked or "pilot_not_comparable"
    complete = not pending and not blocked
    status = "blocked" if blocked else "processed" if complete else "checkpoint"
    document = dict(
        inputs=data["inputs"],
        plan=plan,
        plan_sha256=digest,
        links=links,
        comparisons=groups,
        summary=summary,
        finished_at=utc_now(),
        actual=actual,
        pilot=pilot,
        complete=complete,
        status=status,
        remaining_tasks=len(pending),
        uncertain_files=_held(settings, data, pending[0]) if blocked == "uncertain_previous_attempt" else [],
        provider_pause=reason,
        reason=blocked or reason,
        **source.FLAGS,
    )
    _confirm(data)
    ref = write_object(settings, source.root(settings, "runs"), document)
    if data["reader"].json(ref) != document:
        raise ValueError("unit_review_run_readback_changed")
    return {k: v for k, v in document.items() if k not in ("inputs", "links", "comparisons", "plan")} | dict(
        receipt=ref
    )


def run(settings, *, write=False, plan_sha256=None):
    if type(write) is not bool or (
        not write and plan_sha256 is not None or write and not re.fullmatch("[a-f0-9]{64}", plan_sha256 or "")
    ):
        raise ValueError("invalid_unit_review_consent")
    with ExitStack() as stack:
        if write:
            for name in LOCKS:
                stack.enter_context(exclusive_file_lock(within_root(settings.state, name)))
        return _execute(settings, _load(settings), write, plan_sha256)


def verify(settings, receipt_sha256):
    if not re.fullmatch("[a-f0-9]{64}", receipt_sha256):
        raise ValueError("invalid_unit_review_receipt")
    data = _load(settings)
    data["inputs"]["rules"] = for_receipt(data["inputs"]["rules"], receipt_sha256)
    path = source.root(settings, "runs/" + receipt_sha256 + ".json")
    ref = dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=receipt_sha256)
    doc = data["reader"].json(ref)
    plan = doc["plan"]
    if (
        doc["inputs"] != data["inputs"]
        or plan["input_hash"] != fingerprint(data["inputs"])
        or fingerprint(plan) != doc["plan_sha256"]
        or any(doc[k] is not v for k, v in source.FLAGS.items())
        or plan["blocked_by"]
        or plan["links"] != doc["links"][: len(plan["links"])]
    ):
        raise ValueError("unit_review_unbound_run")
    links, known, pending, _ = requests.inventory(settings, data, pinned=doc["links"])
    tasks = [t for g in data["batches"] for t in g]
    earlier = len(plan["links"])
    groups_before = requests.select(data, known, tasks[earlier:])
    if (
        plan["selected"] != [t for g in groups_before for t in g]
        or plan["upper"] != requests.controls._cost(groups_before)
        or any(
            data["reader"].json(link["attempt"])["plan_sha256"] != doc["plan_sha256"]
            for link in links[earlier:]
        )
        or (
            doc["reason"] == "uncertain_previous_attempt"
            and (not pending or _held(settings, data, pending[0]) != doc["uncertain_files"])
        )
    ):
        raise ValueError("unit_review_replay_plan_changed")
    groups, summary = _review(settings, data, known, pinned=doc["comparisons"])
    if (
        summary != doc["summary"]
        or len(pending) != doc["remaining_tasks"]
        or doc["pilot"] != requests.pilot(data, known)
        or doc["complete"] is not (not pending and doc["pilot"] == "passed")
        or len(links) > len(plan["links"]) + len(plan["selected"])
        or groups != doc["comparisons"]
    ):
        raise ValueError("unit_review_incomplete_replay")
    _confirm(data, receipt=receipt_sha256)
    return dict(
        status="verified",
        receipt=ref,
        complete=doc["complete"],
        pilot=doc["pilot"],
        summary=summary,
        remaining_tasks=len(pending),
        original_status=doc["status"],
        **source.FLAGS,
    )
