"""One budgeted snapshot per security-day. A complete, reproducible pilot is required before batching."""

from contextlib import ExitStack
from datetime import datetime
import json
import re
from time import monotonic

from . import minute_boundary as review, minute_boundary_store as store, minute_crosscheck_run as controls
from . import ths_history as history
from .config import within_root
from .ifind_auction_job import CHINA, ServiceError
from .infra.artifacts import file_reference, json_new, utc_now
from .infra.hashing import fingerprint
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader, write_object
from .ths_history_budget import HistoryProvider, Limits, Paused, update_due
from .ths_index_job import budgeted_request
from .ths_index_provider import ThsIndexProvider

CELL_LIMIT = Limits().max_market_cells
SECONDS = 300


class _Client(controls._OneShot):
    def __init__(self, tasks):
        super().__init__()
        self.pending = {fingerprint(t["query"]) for t in tasks}

    def request(self, endpoint, body):
        if endpoint == "get_data_volume":
            return super().request(endpoint, body)
        key = fingerprint(body)
        if endpoint != review.snapshot.ENDPOINT or key not in self.pending or not self.token:
            raise ServiceError("unauthorized_snapshot_query")
        self.pending.remove(key)
        return self.post(endpoint, {"access_token": self.token}, body)


def _case(data, task):
    return data["cases"][task["day"], task["code"]]


def _digest(data, refs):
    return fingerprint(dict(kind=review.KIND, parent=data["source"], rules=store.rules(),
                            approved=data["tasks"], earlier=refs))


def _evaluate(task, case, raw, pilot):
    if "failure" in raw:
        return dict(status="service_failure", reason=raw["failure"]), "service_failure"
    try:
        outcome = review.assess(task, case, raw["result"])
    except (TypeError, KeyError, IndexError, ValueError, ArithmeticError) as exc:
        reason = str(exc) if type(exc) is ValueError and re.fullmatch("[a-z_]+", str(exc)) else "invalid_data"
        return dict(status="invalid_snapshot", reason=reason), "invalid_snapshot"
    stop = "pilot_not_supported" if pilot and outcome["status"] != "supported" else None
    return outcome, stop


def _replay(settings, reader, data, refs, ref):
    record = reader.json(ref)
    task = data["tasks"][len(refs)]
    case = _case(data, task)
    folder = store.request_dir(settings, task)
    if (reader.file(ref) != store.folder(settings, "runs/" + ref["sha256"] + ".json")
            or record["kind"] != review.KIND or record["source"] != data["source"]
            or record["sources"] != case["sources"] or record["request"] != task or record["prior"] != refs
            or record["plan_sha256"] != _digest(data, refs) or record["rules"] != store.rules()
            or record["research_ready"] is not False or record["replaces_minutes"] is not False
            or reader.file(record["attempt"]) != folder / "attempt.json"
            or reader.file(record["reply"]) != folder / "replies" / (record["reply"]["sha256"] + ".json")):
        raise ValueError("unbound_boundary_record")
    marker, raw = reader.json(record["attempt"]), reader.json(record["reply"])
    outcome, stop = _evaluate(task, case, raw, not refs)
    if (marker["request"] != task or marker["plan_sha256"] != record["plan_sha256"]
            or raw["attempt"] != record["attempt"] or outcome != record["decision"] or stop != record["stop"]):
        raise ValueError("boundary_replay_failed")
    return record


def _stats(records):
    rows = [r for record in records for r in record["decision"].get("rows", [])]
    return dict(
        securities=len(records), episodes=len(rows),
        supports_ifind=sum(r["boundary"] == "supports_ifind" for r in rows),
        supports_panda=sum(r["boundary"] == "supports_panda" for r in rows),
        uncertain=sum(r["boundary"] in ("unresolved", "clock_uncertain") for r in rows),
        confirmed_rejoins=sum(r["snapshot_supports_rejoin"] for r in rows),
        exact_label_flags=sum("exact_boundary_tick_excluded" in r["flags"] for r in rows),
        same_vendor_as_high_frequency=True, shifts_applied=False,
    )


def _inventory(settings, data):
    reader = PublicationReader(settings)
    refs, records = [], []
    blocked = None
    for task in data["tasks"]:
        folder = store.request_dir(settings, task)
        if not folder.exists():
            break
        if not (folder / "confirmed.json").is_file():
            blocked = "unconfirmed_attempt"
            break
        ref = json.loads((folder / "confirmed.json").read_bytes())
        record = _replay(settings, reader, data, refs, ref)
        refs.append(ref)
        records.append(record)
        if record["stop"]:
            blocked = record["stop"]
            break
    reader.confirm_unchanged()
    return refs, records, blocked


def _prepare(settings, data, max_steps):
    refs, records, blocked = _inventory(settings, data)
    remaining = data["tasks"][len(records):]
    if any(store.request_dir(settings, t).exists() or store.duplicate(settings, t) for t in remaining):
        blocked = blocked or "duplicate_or_out_of_order_request"
    now = datetime.now(CHINA)
    gate = history.admission(settings, now)
    reserves = history._reserves(settings, gate) if gate["ready"] else None
    if not gate["ready"] or gate["day"] < max(t["day"] for t in data["tasks"]):
        blocked = blocked or "daily_pending"
    elif update_due(now, SECONDS):
        blocked = blocked or "scheduled_update_due"
    chosen = []
    for task in remaining[:max_steps if refs else 1]:
        if blocked or sum(t["upper"] for t in chosen) + task["upper"] > CELL_LIMIT:
            break
        chosen.append(task)
    result = dict(status="plan", source=data["source"], registered=review.describe(data["tasks"]),
                  scheduled=review.describe(chosen), selected=chosen, remaining=review.describe(remaining),
                  completed=_stats(records), reserves=reserves, weekly_reserve_fraction=.2, blocked_by=blocked,
                  close_day=gate["day"], max_seconds=SECONDS, pilot=not refs, plan_sha256=_digest(data, refs) if chosen else None,
                  research_ready=False, replaces_minutes=False)
    return result, refs, records


def _send(settings, provider, data, task, refs, reserves):
    target = store.request_dir(settings, task)
    if target.exists() or store.duplicate(settings, task):
        raise Paused("already_attempted")
    digest = _digest(data, refs)
    attempt, reply = {}, {}

    def fetch():
        provider.check_time()
        json_new(target / "attempt.json", dict(request=task, plan_sha256=digest, started_at=utc_now()))
        attempt.update(file_reference(settings, target / "attempt.json"))
        try:
            outcome = dict(result=provider.client.request(task["endpoint"], task["query"]))
        except ServiceError as exc:
            outcome = dict(failure=exc.category, code=exc.code if type(exc.code) is int else None)
        reply.update(write_object(settings, within_root(target, "replies"),
                                  dict(attempt=attempt, received=utc_now(), **outcome)))
        return outcome.get("result", {})

    try:
        budgeted_request(settings, provider, "market", task["upper"], fetch, queued_reserve=reserves["market"])
    except ValueError as exc:
        if not reply:
            raise Paused("quota_reserve" if str(exc).startswith("quota_reserve") else "invalid_billing") from None
    case = _case(data, task)
    reader = PublicationReader(settings)
    decision, stop = _evaluate(task, case, reader.json(reply), not refs)
    if (provider.overrun or provider.unknown) and not stop:
        raise ValueError("unknown_or_excess_billing")
    record = dict(kind=review.KIND, rules=store.rules(), source=data["source"], sources=case["sources"],
                  request=task, prior=refs.copy(), plan_sha256=digest, attempt=attempt, reply=reply, decision=decision,
                  stop=stop, research_ready=False, replaces_minutes=False,
                  run_budget_to_date=provider.summary() | dict(http_calls=provider.client.http.calls))
    ref = write_object(settings, store.folder(settings, "runs"), record)
    json_new(target / "confirmed.json", ref)
    if _replay(settings, reader, data, refs, ref) != record:
        raise ValueError("boundary_readback_failed")
    reader.confirm_unchanged()
    return record, ref


def run(settings, *, write=False, plan_sha256=None, max_steps=1):
    if type(write) is not bool:
        raise ValueError("invalid_boundary_write")
    if type(max_steps) is not int or not 1 <= max_steps <= 21:
        raise ValueError("invalid_boundary_steps")
    if not write:
        if plan_sha256 is not None:
            raise ValueError("unexpected_boundary_plan")
        return _prepare(settings, store.source(settings), max_steps)[0]
    if not re.fullmatch("[0-9a-f]{64}", plan_sha256 or ""):
        raise ValueError("missing_boundary_plan")
    origin, started = datetime.now(CHINA), monotonic()
    if update_due(origin, SECONDS):
        return dict(status="blocked", reason="scheduled_update_due")
    with ExitStack() as stack:
        for name in ("after_close.lock", "ths_indices_after_close.lock", "minute_crosscheck.lock",
                     "minute_intraday.lock", "minute_snapshot_review.lock", "minute_boundary.lock"):
            stack.enter_context(exclusive_file_lock(within_root(settings.state, name)))
        data = store.source(settings)
        plan, refs, records = _prepare(settings, data, max_steps)
        tasks = plan["selected"]
        if not tasks or plan_sha256 != plan["plan_sha256"]:
            return dict(status="blocked", reason=plan["blocked_by"] or "stale_or_exhausted_plan")
        upper = plan["scheduled"]["market_cells"]
        limits = Limits(max_calls=len(tasks), max_cells=upper, max_market_cells=upper,
                        max_basic_cells=1, max_seconds=SECONDS).validate()
        client = _Client(tasks)
        provider = HistoryProvider(ThsIndexProvider(client), limits, origin, plan["close_day"], independent=True)
        provider.deadline = started + SECONDS
        client.http = controls._MeteredSession(client.http, provider, 4 * len(tasks))
        stop = None
        prior = len(refs)
        try:
            for task in tasks:
                provider.check_time()
                record, ref = _send(settings, provider, data, task, refs, plan["reserves"])
                records.append(record)
                refs.append(ref)
                stop = record["stop"]
                if stop:
                    break
        except Paused as exc:
            stop = str(exc)
        except ServiceError as exc:
            stop = exc.category
        finally:
            client.http.close()
        done = len(refs) == len(data["tasks"])
        return dict(status="blocked" if stop else "processed" if done else "checkpoint", reason=stop,
                    budget=provider.summary() | dict(http_calls=client.http.calls), summary=_stats(records),
                    new_receipts=refs[prior:], receipt=refs[-1] if len(refs) > prior else None,
                    next_plan_sha256=None if stop or done else _digest(data, refs),
                    research_ready=False, replaces_minutes=False)


def verify(settings, receipt_sha256):
    """Replay the entire signed prefix even after additional checks have completed."""
    if not re.fullmatch("[a-f0-9]{64}", receipt_sha256):
        raise ValueError("invalid_boundary_digest")
    data = store.source(settings)
    reader = PublicationReader(settings)
    path = store.folder(settings, f"runs/{receipt_sha256}.json")
    ref = dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=receipt_sha256)
    order = [*reader.json(ref)["prior"], ref]
    if len(order) > len(data["tasks"]):
        raise ValueError("unexpected_boundary_length")
    records = []
    for i, item in enumerate(order):
        if records and records[-1]["stop"]:
            raise ValueError("continued_after_stopped_boundary")
        records.append(_replay(settings, reader, data, order[:i], item))
    reader.confirm_unchanged()
    return dict(status="verified", receipt=ref, summary=_stats(records), stop=records[-1]["stop"],
                all_requested=len(order) == len(data["tasks"]), research_ready=False, replaces_minutes=False)
