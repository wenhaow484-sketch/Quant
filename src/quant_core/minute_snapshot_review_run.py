"""Single, immutable iFinD snapshot probes. Recheck all earlier steps before accepting the next plan."""

from contextlib import ExitStack
from datetime import datetime
import json
import re
from time import monotonic

from . import minute_crosscheck_run as controls, minute_snapshot_review as check, minute_snapshot_review_store as store
from . import ths_history
from .minute_replay_rules import for_receipt
from .config import within_root
from .ifind_auction_job import CHINA, ServiceError
from .infra.artifacts import file_reference, json_new, utc_now
from .infra.hashing import fingerprint
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader, write_object
from .ths_history_budget import HistoryProvider, Limits, Paused, update_due
from .ths_index_job import budgeted_request
from .ths_index_provider import ThsIndexProvider

SECONDS = 180
WINDOWS = tuple(check.task(i) for i in range(len(check.WINDOWS)))


class _Once(controls._OneShot):
    def __init__(self, request):
        super().__init__()
        self.requested = request
        self.sent = False

    def request(self, endpoint, body):
        if endpoint == "get_data_volume":
            return super().request(endpoint, body)
        if self.sent or endpoint != check.ENDPOINT or body != self.requested["query"] or not self.token:
            raise ServiceError("unexpected_snapshot_request")
        self.sent = True
        return self.post(endpoint, {"access_token": self.token}, body)


def _analyse(request, case, raw):
    if "failure" in raw:
        return dict(status="service_failure", reason=raw["failure"]), True
    try:
        decision = check.assess(request, case, raw["result"])
    except (ValueError, KeyError, IndexError, TypeError, OverflowError, ArithmeticError) as exc:
        reason = str(exc) if type(exc) is ValueError and re.fullmatch("[a-z_]+", str(exc)) else "invalid_data"
        return dict(status="invalid_snapshot", reason=reason), True
    # A price disagreement remains evidence. Do not expand on a first probe with no comparable timestamp.
    pilot = decision["rows"][0]
    stop = request["position"] == 0 and (pilot["snapshot"] is None or pilot["age_seconds"] >= 60)
    return decision, stop


def _plan(data, completed, request, *, replay_rules=None):
    rules = store.rules() if replay_rules is None else replay_rules
    return fingerprint(dict(kind=check.KIND, source=data["parent"], rules=rules,
                            approved=WINDOWS, completed=completed, selected=request))


def _case(data, request):
    return data["cases"][request["day"], request["code"]]


def _replay(settings, data, request, completed, ref):
    reader = PublicationReader(settings)
    report = reader.json(ref)
    rules = for_receipt(store.rules(), ref["sha256"])
    path = store.request_folder(settings, request)
    case = _case(data, request)
    if (reader.file(ref) != store.folder(settings, "runs/" + ref["sha256"] + ".json")
            or reader.file(report["attempt"]) != path / "attempt.json"
            or reader.file(report["reply"]) != path / "replies" / (report["reply"]["sha256"] + ".json")
            or report["source"] != data["parent"] or report["sources"] != case["sources"]
            or report["kind"] != check.KIND or report["rules"] != rules or report["request"] != request
            or report["research_ready"] is not False or report["replaces_minutes"] is not False
            or report["prior"] != completed or report["plan_sha256"] != _plan(data, completed, request, replay_rules=rules)):
        raise ValueError("unbound_snapshot_report")
    marker, raw = reader.json(report["attempt"]), reader.json(report["reply"])
    decision, stop = _analyse(request, case, raw)
    if (marker["request"] != request or marker["plan_sha256"] != report["plan_sha256"]
            or raw["attempt"] != report["attempt"] or report["decision"] != decision or report["stop"] is not stop):
        raise ValueError("snapshot_check_failed")
    reader.confirm_unchanged()
    return report


def _summary(report, ref):
    result = report["decision"]
    return dict(receipt=ref, status=result["status"], stop=report["stop"], budget=report["budget"],
                summary=result.get("summary"), reason=result.get("reason"),
                rows=result["rows"] if len(result.get("rows", [])) <= 2 and "rows" in result else None)


def _inventory(settings, data, until=None):
    completed = []
    blocked = None
    for request in WINDOWS:
        path = store.request_folder(settings, request)
        if not path.exists():
            break
        confirmed = path / "confirmed.json"
        if not confirmed.is_file():
            blocked = "unconfirmed_attempt"
            break
        ref = json.loads(confirmed.read_bytes())
        report = _replay(settings, data, request, completed, ref)
        completed.append(_summary(report, ref))
        if until and until == ref["sha256"]:
            return completed, None
        if report["stop"]:
            blocked = "unusable_snapshot_or_billing"
            break
    if until:
        raise ValueError("unverified_snapshot_receipt")
    return completed, blocked


def _prepare(settings, data):
    completed, blocked = _inventory(settings, data)
    remaining = WINDOWS[len(completed):]
    if any(store.request_folder(settings, t).exists() or store.previous(settings, t) for t in remaining):
        blocked = blocked or "duplicate_or_out_of_order_snapshot"
    now = datetime.now(CHINA)
    gate = ths_history.admission(settings, now)
    reserves = ths_history._reserves(settings, gate) if gate["ready"] else None
    if not gate["ready"] or gate["day"] < max(t["day"] for t in WINDOWS):
        blocked = blocked or "daily_pending"
    elif update_due(now, SECONDS):
        blocked = blocked or "scheduled_update_due"
    selected = remaining[0] if remaining and not blocked else None
    return dict(
        status="plan", source=data["parent"], completed=completed, selected=selected, blocked_by=blocked,
        plan_sha256=_plan(data, completed, selected) if selected else None,
        remaining_upper=dict(calls=len(remaining), quota_checks=len(remaining), http=4 * len(remaining),
                             market_cells=sum(t["upper"] for t in remaining)),
        per_run=dict(calls=1, quota_checks=1, http=4, seconds=SECONDS), close_day=gate["day"], reserves=reserves,
        deferred_for_separate_approval=data["deferred"], research_ready=False, replaces_minutes=False,
    )


def _collect(settings, data, plan, provider):
    request = plan["selected"]
    path = store.request_folder(settings, request)
    if path.exists() or store.previous(settings, request):
        return dict(status="blocked", reason="already_attempted")
    attempt, reply = {}, {}

    def fetch():
        provider.check_time()
        json_new(path / "attempt.json", dict(request=request, plan_sha256=plan["plan_sha256"], started_at=utc_now()))
        attempt.update(file_reference(settings, path / "attempt.json"))
        try:
            result = dict(result=provider.client.request(check.ENDPOINT, request["query"]))
        except ServiceError as exc:
            result = dict(failure=exc.category, service_code=exc.code if type(exc.code) is int else None)
        reply.update(write_object(settings, within_root(path, "replies"),
                                  dict(attempt=attempt, received=utc_now(), **result)))
        return result.get("result", {})

    failure = None
    try:
        budgeted_request(settings, provider, "market", request["upper"], fetch, queued_reserve=plan["reserves"]["market"])
    except Paused as exc:
        failure = str(exc)
    except ServiceError as exc:
        failure = exc.category
    except ValueError as exc:
        failure = "quota_reserve" if str(exc).startswith("quota_reserve") else "invalid_response_or_billing"
    budget = provider.summary() | dict(http_calls=provider.client.http.calls)
    if not reply:
        return dict(status="blocked", reason=failure or "unconfirmed_attempt", budget=budget)
    case = _case(data, request)
    decision, stop = _analyse(request, case, PublicationReader(settings).json(reply))
    if (provider.overrun or provider.unknown or failure) and not stop:
        raise ValueError("unconfirmed_snapshot_billing")
    saved = dict(kind=check.KIND, source=data["parent"], sources=case["sources"], request=request, attempt=attempt,
                 reply=reply, prior=plan["completed"], plan_sha256=plan["plan_sha256"], rules=store.rules(),
                 decision=decision, stop=stop, budget=budget, replaces_minutes=False, research_ready=False)
    ref = write_object(settings, store.folder(settings, "runs"), saved)
    json_new(path / "confirmed.json", ref)
    if _replay(settings, data, request, plan["completed"], ref) != saved:
        raise ValueError("snapshot_publication_failed")
    current = _summary(saved, ref)
    completed = [*plan["completed"], current]
    following = None if stop or len(completed) == len(WINDOWS) else WINDOWS[len(completed)]
    return dict(status="blocked" if stop else "checkpoint" if following else "processed", current=current, receipt=ref,
                next_plan_sha256=_plan(data, completed, following) if following else None, next_request=following,
                research_ready=False, replaces_minutes=False)


def run(settings, *, write=False, plan_sha256=None):
    if not write:
        if plan_sha256 is not None:
            raise ValueError("unexpected_snapshot_plan_id")
        return _prepare(settings, store.source(settings))
    if not re.fullmatch("[0-9a-f]{64}", plan_sha256 or ""):
        raise ValueError("missing_snapshot_plan")
    origin, started = datetime.now(CHINA), monotonic()
    if update_due(origin, SECONDS):
        return dict(status="blocked", reason="scheduled_update_due")
    with ExitStack() as stack:
        for name in ("after_close.lock", "ths_indices_after_close.lock", "minute_crosscheck.lock",
                     "minute_intraday.lock", "minute_snapshot_review.lock"):
            stack.enter_context(exclusive_file_lock(within_root(settings.state, name)))
        data = store.source(settings)
        plan = _prepare(settings, data)
        if plan["blocked_by"] or not plan["selected"] or plan["plan_sha256"] != plan_sha256:
            return dict(status="blocked", reason=plan["blocked_by"] or "stale_or_exhausted_plan")
        request = plan["selected"]
        limits = Limits(max_seconds=SECONDS, max_calls=1, max_market_cells=request["upper"],
                        max_cells=request["upper"], max_basic_cells=1).validate()
        client = _Once(request)
        provider = HistoryProvider(ThsIndexProvider(client), limits, origin, plan["close_day"], independent=True)
        provider.deadline = started + SECONDS
        client.http = controls._MeteredSession(client.http, provider, 4)
        try:
            return _collect(settings, data, plan, provider)
        finally:
            client.http.close()


def verify(settings, receipt_sha256):
    if not re.fullmatch("[0-9a-f]{64}", receipt_sha256):
        raise ValueError("invalid_snapshot_receipt")
    completed, _ = _inventory(settings, store.source(settings), until=receipt_sha256)
    return dict(status="verified", completed=completed, windows=len(completed), research_ready=False,
                replaces_minutes=False, scope_complete=len(completed) == len(WINDOWS))
