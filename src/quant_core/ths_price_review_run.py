"""One explicitly authorized, single-session THS price probe. No official writes, retries or warmups."""

from contextlib import ExitStack
from datetime import datetime
import re
from time import monotonic

from . import ths_history as history, ths_index_job as job, ths_price_review as review
from .config import within_root
from .ifind_auction_job import CHINA, Client, ServiceError
from .infra.artifacts import file_reference, json_new, utc_now
from .infra.locking import exclusive_file_lock
from .infra.publication import write_object
from .ths_history_budget import HistoryProvider, Limits, Paused, update_due
from .ths_index_provider import ThsIndexProvider

LIMITS = Limits(max_calls=1, max_cells=7, max_market_cells=7, max_basic_cells=1, max_seconds=120)
HTTP_LIMIT = 4


class _Once(Client):
    """Only the free quota request may renew credentials. No replay of the charged POST."""

    def __init__(self, day):
        super().__init__()
        self.day = day
        self.sent = False

    def request(self, endpoint, body):
        if endpoint == "get_data_volume":
            return super().request(endpoint, body)
        if endpoint != "history_data" or body != review.query(self.day) or self.sent:
            raise ServiceError("unexpected_price_request")
        if not self.token:
            raise ServiceError("authentication")
        self.sent = True
        return self.post(endpoint, {"access_token": self.token}, body)


class _Bounded:
    def __init__(self, http, provider):
        self.http, self.provider, self.calls = http, provider, 0

    def post(self, *args, **kwargs):
        self.provider.check_time()
        remaining = min(self.provider.deadline - monotonic(),
                        (self.provider.wall_deadline - datetime.now(CHINA)).total_seconds())
        if remaining < 1 or self.calls >= HTTP_LIMIT:
            raise Paused("physical_request_limit")
        self.calls += 1
        kwargs["timeout"] = (min(10, remaining * .2), min(55, remaining * .7))
        return self.http.post(*args, **kwargs)

    def close(self):
        self.http.close()


def _prepare(settings):
    plan, original = review.inventory(settings)
    now = datetime.now(CHINA)
    gate = history.admission(settings, now)
    reserves = history._reserves(settings, gate) if gate["ready"] else None
    reason = plan["blocked_by"]
    if not gate["ready"] or gate["day"] < review.DAYS[0]:
        reason = reason or "daily_pending"
    if update_due(now, LIMITS.max_seconds):
        reason = reason or "scheduled_update_due"
    day = plan["selected"]
    plan.update(status="plan", index_code=review.CODE, close_day=gate["day"], closing_pending=gate["pending"],
                blocked_by=reason, reserves=reserves, weekly_reserve_fraction=0.2,
                request=review.query(day) if day else None, original=original.get(day),
                upper_bound=dict(calls=1, quota_checks=1, http=HTTP_LIMIT, market_cells=7, seconds=LIMITS.max_seconds),
                research_ready=False, replaces_partition=False)
    return plan, original


def _send(settings, provider, plan, day, original):
    target = review.attempt(settings, day)
    if target.exists():
        raise Paused("single_day_already_requested")
    marker, reply = {}, {}

    def fetch():
        provider.check_time()
        json_new(target / "attempt.json", dict(endpoint="history_data", request=review.query(day),
                 started_at=utc_now(), plan_sha256=plan["plan_sha256"]))
        marker.update(file_reference(settings, target / "attempt.json"))
        try:
            payload = provider.quotes([review.CODE], day, day)
            outcome = dict(payload=payload)
        except ServiceError as exc:
            # The guarded client may suppress an error body. Preserve the typed failure only.
            outcome = dict(service_failure=exc.category, service_code=exc.code if type(exc.code) is int else None)
        reply.update(write_object(settings, within_root(target, "replies"),
                                  dict(marker=marker, observed_at=utc_now(), **outcome)))
        return outcome.get("payload", {})

    failure = None
    try:
        job.budgeted_request(settings, provider, "market", 7, fetch, queued_reserve=plan["reserves"]["market"])
    except Paused as exc:
        failure = str(exc)
    except ServiceError as exc:
        failure = exc.category
    except ValueError as exc:
        failure = "quota_reserve" if str(exc).startswith("quota_reserve") else "invalid_response_or_billing"
    budget = provider.summary() | dict(http_calls=provider.client.http.calls)
    if not reply:
        return dict(status="blocked", reason=failure or "missing_confirmation", budget=budget,
                    unconfirmed_attempt=target.exists())
    before = original[day]
    raw = review.PublicationReader(settings).json(reply)
    decision = review._result(day, before["values"], raw)
    if provider.unknown or provider.overrun:
        failure = "unconfirmed_or_excess_billing"
    if decision["status"] != "complete_price_candidate":
        failure = failure or "no_confirmed_price_improvement"
    result = dict(kind=review.KIND, plan_sha256=plan["plan_sha256"], rules=review.rules(),
                  index_code=review.CODE, day=day, original=before, marker=marker, reply=reply,
                  decision=decision, budget=budget, research_ready=False, replaces_partition=False,
                  status="blocked" if failure else "candidate", reason=failure)
    ref = write_object(settings, review.folder(settings, "runs"), result)
    json_new(target / "confirmed.json", ref)
    if review.replay(settings, ref, original) != result:
        raise ValueError("price_probe_readback_failed")
    return result | dict(receipt=ref)


def run(settings, *, write=False, plan_sha256=None, day=None):
    if not write:
        if day is not None or plan_sha256 is not None:
            raise ValueError("unexpected_offline_selection")
        return _prepare(settings)[0]
    if day not in review.DAYS or not re.fullmatch("[0-9a-f]{64}", plan_sha256 or ""):
        raise ValueError("price_review_requires_plan_and_day")
    started, origin = monotonic(), datetime.now(CHINA)
    if update_due(origin, LIMITS.max_seconds):
        return dict(status="blocked", reason="scheduled_update_due")
    with ExitStack() as stack:
        for lock in ("after_close.lock", "ths_indices_after_close.lock", review.store.KIND + "/quote_batch.lock",
                     "ths_price_review.lock"):
            stack.enter_context(exclusive_file_lock(within_root(settings.state, lock)))
        plan, original = _prepare(settings)
        reason = plan["blocked_by"] or plan["excluded"].get(day)
        if day in plan["completed"]:
            reason = "single_day_already_requested"
        if plan_sha256 != plan["plan_sha256"]:
            reason = reason or "stale_price_plan"
        if day != plan["selected"]:
            reason = reason or "pilot_day_required"
        if reason:
            return dict(status="blocked", reason=reason)
        client = _Once(day)
        provider = HistoryProvider(ThsIndexProvider(client), LIMITS, origin, plan["close_day"], independent=True)
        provider.deadline = started + LIMITS.max_seconds
        client.http = _Bounded(client.http, provider)
        try:
            return _send(settings, provider, plan, day, original)
        finally:
            client.http.close()


def verify(settings, receipt_sha256):
    if not re.fullmatch("[0-9a-f]{64}", receipt_sha256):
        raise ValueError("invalid_review_digest")
    path = review.folder(settings, "runs/" + receipt_sha256 + ".json")
    ref = dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=receipt_sha256)
    report = review.replay(settings, ref, review.source(settings))
    return report | dict(receipt=ref, verified=True)
