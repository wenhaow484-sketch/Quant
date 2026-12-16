"""Explicit, bounded iFinD requests. The offline reconciler never constructs a client."""

from contextlib import nullcontext, ExitStack
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from time import monotonic

from . import minute_crosscheck as check, ths_history
from .config import within_root
from .ifind_auction_job import CHINA, Client, ServiceError
from .infra.artifacts import json_new, utc_now
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import write_object
from .minute_catalog import partitions
from .ths_history_budget import HistoryProvider, Limits, Paused, update_due
from .ths_index_job import budgeted_request
from .ths_index_provider import ThsIndexProvider


class _OneShot(Client):
    """Only the preceding quota query can refresh authentication. No business request is retried."""

    def request(self, endpoint, body):
        if endpoint == "get_data_volume":
            return super().request(endpoint, body)
        if endpoint not in check.ENDPOINTS or not self.token:
            raise ServiceError("authentication")
        return self.post(endpoint, {"access_token": self.token}, body)


class _MeteredSession:
    """Wrap the existing guarded session after rate limiting, including token and quota traffic."""

    def __init__(self, http, provider, max_http):
        self.http, self.provider, self.max_http = http, provider, max_http
        self.calls = 0

    def post(self, *args, **kwargs):
        self.provider.check_time()
        remaining = min(self.provider.deadline - monotonic(),
                        (self.provider.wall_deadline - datetime.now(CHINA)).total_seconds())
        if remaining < 1:
            raise Paused("deadline")
        if self.calls >= self.max_http:
            raise Paused("max_http")
        self.calls += 1
        kwargs["timeout"] = (min(10, remaining * 0.2), min(55, remaining * 0.7))
        return self.http.post(*args, **kwargs)

    def close(self):
        self.http.close()


def _limits(max_days, max_batches, max_http, options):
    max_batches = max_days if max_batches is None else max_batches
    for value in (max_batches, max_days):
        if type(value) is not int or not 1 <= value <= 80:
            raise ValueError("invalid_day_or_batch_limit")
    ceiling = max_batches * check.MAX_CODES
    defaults = dict(max_seconds=120, max_calls=max_batches * 2, max_basic_cells=ceiling,
                    max_market_cells=ceiling * len(check.FIELDS), max_cells=ceiling * (1 + len(check.FIELDS)))
    limits = Limits(**(defaults | options)).validate()
    http = 4 * limits.max_calls if max_http is None else max_http
    if type(http) is not int or not 1 <= http <= 640:
        raise ValueError("invalid_crosscheck_http_limit")
    return limits, max_batches, http


def _cost(batches):
    tasks = [task for batch in batches for task in batch]
    totals = {kind: sum(t["upper"] for t in tasks if t["kind"] == kind) for kind in ("basic", "market")}
    return dict(batches=len(batches), days=len({t["day"] for t in tasks}), business_calls=len(tasks),
                quota_checks=len(tasks), http_upper=4 * len(tasks), cells=sum(totals.values()), **totals)


def _select(pending, day, max_days, max_batches, limits, http):
    chosen, dates, calls = [], set(), 0
    charged = dict(basic=0, market=0)
    for batch in pending:
        stamp = batch[0]["day"]
        if day and day != stamp:
            continue
        dates.add(stamp)
        if len(dates) > max_days or len(chosen) >= max_batches:
            break
        selected = []
        for task in batch:
            kind, upper = task["kind"], task["upper"]
            # At most one quota call, one refresh and one repeated quota call, then one data call.
            if (calls >= limits.max_calls or 4 * (calls + 1) > http
                    or sum(charged.values()) + upper > limits.max_cells
                    or charged[kind] + upper > getattr(limits, "max_" + kind + "_cells")):
                return chosen + ([selected] if selected else [])
            calls += 1
            charged[kind] += upper
            selected.append(task)
        chosen.append(selected)
    return chosen


def _send(settings, provider, reserves, source, task):
    folder = check.request_dir(settings, task)
    if check.cached(settings, source["reader"], task) is not None:
        raise Paused("request_already_attempted")

    def fetch():
        # An interrupted transfer may already be billable. Never auto-retry a marker without a receipt.
        provider.check_time()
        json_new(folder / "attempt.json", dict(request=task, started_at=utc_now()))
        reply = provider.client.request(task["endpoint"], task["query"])
        ref = write_object(settings, within_root(folder, "receipts"), dict(
            endpoint=task["endpoint"], query=task["query"], observed_at=utc_now(), result=reply))
        json_new(folder / "confirmed.json", ref)
        return reply

    queued = reserves["market"] if task["kind"] == "market" else reserves["auction"] + reserves["basic"]
    budgeted_request(settings, provider, task["kind"], task["upper"], fetch, queued_reserve=queued)
    if provider.overrun or provider.unknown:
        raise Paused("unconfirmed_or_excess_billing")
    return check.cached(settings, source["reader"], task)


def _check_source(settings, source):
    source["reader"].confirm_unchanged()
    report = source["report"]
    if source["parts"] != list(reversed(partitions(settings, report["start"], report["through"]))):
        raise ValueError("crosscheck_source_changed")


def _collect(settings, source, batches, known, report, origin, started, limits):
    client = _OneShot()
    provider = HistoryProvider(ThsIndexProvider(client), limits, origin, report["close_day"], independent=True)
    provider.deadline = started + limits.max_seconds
    client.http = _MeteredSession(client.http, provider, report["limits"]["max_http"])
    try:
        for batch in batches:
            for task in batch:
                provider.check_time()
                known[fingerprint(task)] = _send(settings, provider, report["reserves"], source, task)
                provider.check_time()
    except Paused as exc:
        report.update(status="blocked" if provider.overrun or provider.unknown else "checkpoint", reason=str(exc))
    except ServiceError as exc:
        report.update(status="provider_paused", reason=exc.category)
    except ValueError as exc:
        report.update(status="blocked", reason="quota_reserve" if str(exc).startswith("quota_reserve")
                      else "invalid_receipt_or_billing")
    finally:
        if provider.overrun or provider.unknown:
            report["unconfirmed"].append(task)
        report["actual"] = provider.summary() | dict(http_calls=client.http.calls)
        client.http.close()


def _execute(settings, version, digest, write, details, day, max_days, batches_cap, http, limits, origin, started):
    source = check.load_source(settings, version, digest)
    if day and day not in {batch[0]["day"] for batch in source["batches"]}:
        raise ValueError("unknown_crosscheck_day")
    known, pending, uncertain = check.inventory(settings, source)
    rows = check.reconcile(source, known)
    stats = check.summary(rows)
    trial = stats["new_daily_match"] == 0
    chosen = _select(pending, day, 1 if trial else max_days, 1 if trial else batches_cap, limits, http)
    now = datetime.now(CHINA)
    gate = ths_history.admission(settings, now)
    reserves = ths_history._reserves(settings, gate) if gate["ready"] else None
    report = dict(
        contract=check.CONTRACT, source=source["manifest"], source_version=version,
        rules={Path(p).name: sha256(p) for p in (__file__, check.__file__)},
        limits=asdict(limits) | dict(max_days=max_days, max_batches=batches_cap, max_http=http),
        registered_scope=source["scope"], close_day=gate["day"], closing_pending=gate["pending"],
        weekly_reserve_fraction=0.20, reserves=reserves, single_batch_trial=trial, requested_day=day,
        work_remaining_before_run=_cost(pending), scheduled_upper=_cost(chosen),
        selected_days=list(dict.fromkeys(batch[0]["day"] for batch in chosen)),
        first_batch=chosen[0][0]["codes"] if chosen else [], unconfirmed=uncertain, summary=stats,
        research_ready=False, replaces_minutes=False, status="plan" if not write else "running",
    )
    block = None
    if uncertain:
        block = "unconfirmed_attempt"
    elif not gate["ready"] or source["report"]["through"] > gate["day"]:
        block = "daily_pending"
    elif update_due(origin, limits.max_seconds) or origin.date() != now.date():
        block = "scheduled_update_due"
    elif not chosen and any(not day or day == batch[0]["day"] for batch in pending):
        block = "call_or_cell_limit"
    report["blocked_by"] = block
    if not write:
        return report | (dict(rows=rows) if details else {})
    if block:
        report.update(status="blocked", reason=block)
    elif chosen:
        _check_source(settings, source)
        _collect(settings, source, chosen, known, report, origin, started, limits)
        rows = check.reconcile(source, known)
        report["summary"] = check.summary(rows)
    if report["status"] == "running":
        report.update(status="checkpoint" if report["summary"]["pending"] else "processed")
    _check_source(settings, source)
    report["finished_at"] = utc_now()
    saved = report | dict(rows=rows)
    ref = write_object(settings, within_root(settings.reports, check.FOLDER + "/runs/" + version), saved)
    if source["reader"].json(ref) != saved:
        raise ValueError("crosscheck_readback_failed")
    return (saved if details else report) | dict(receipt=ref)


def run(settings, version, manifest_sha256, *, write=False, day=None, max_days=1, max_batches=None,
        max_http=None, details=False, **options):
    """No writer, login, ledger update or provider request until explicitly authorized."""
    limits, cap, http = _limits(max_days, max_batches, max_http, options)
    origin, started = datetime.now(CHINA), monotonic()
    with ExitStack() if write else nullcontext() as stack:
        if write:
            if update_due(origin, limits.max_seconds):
                return dict(status="blocked", reason="scheduled_update_due")
            for lock in ("after_close.lock", "ths_indices_after_close.lock", "minute_crosscheck.lock"):
                stack.enter_context(exclusive_file_lock(within_root(settings.state, lock)))
        return _execute(settings, version, manifest_sha256, write, details, day, max_days,
                        cap, http, limits, origin, started)
