"""Explicit, independently metered one-day requests and reproducible local intraday audits."""

from contextlib import ExitStack, nullcontext
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
import re
from time import monotonic

from . import minute_crosscheck_run as controls, minute_intraday as compare, minute_intraday_store as store
from . import ths_history
from .config import within_root
from .ifind_auction_job import CHINA, ServiceError
from .infra.artifacts import json_new, utc_now
from .infra.database import memory_database
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import write_object
from .ths_history_budget import HistoryProvider, Paused, update_due
from .ths_index_job import budgeted_request
from .ths_index_provider import ThsIndexProvider


def _rules():
    return {Path(p).name: sha256(p) for p in (__file__, compare.__file__, store.__file__, controls.__file__)}


class _HighFrequency(controls._OneShot):
    """Quota lookup may renew the token. The high-frequency POST is never retried."""

    def request(self, endpoint, body):
        if endpoint == "get_data_volume":
            return super().request(endpoint, body)
        if endpoint != compare.ENDPOINT or not self.token:
            raise ServiceError("authentication")
        return self.post(endpoint, {"access_token": self.token}, body)


def _send(settings, provider, reserves, task):
    folder = store.request_dir(settings, task)
    if store.cached(settings, task) is not None:
        raise Paused("request_already_attempted")

    def fetch():
        provider.check_time()
        json_new(folder / "attempt.json", dict(request=task, started_at=utc_now()))
        reply = provider.client.request(task["endpoint"], task["query"])
        ref = write_object(settings, within_root(folder, "receipts"), dict(
            endpoint=task["endpoint"], query=task["query"], observed_at=utc_now(), result=reply))
        json_new(folder / "confirmed.json", ref)
        return reply

    budgeted_request(settings, provider, "market", task["upper"], fetch, queued_reserve=reserves["market"])
    if provider.overrun or provider.unknown:
        raise Paused("unconfirmed_or_excess_billing")
    return store.cached(settings, task)


def _inventory(settings, db, data, rules, write):
    links = [store.evaluate(settings, db, data, task, ref, rules, prior=True, write=write)
             for task, ref in data["prior"]]
    pending, uncertain = [], []
    pilot_day = blocked = None
    for i, task in enumerate(data["tasks"]):
        ref = store.cached(settings, task)
        if ref is None:
            pending.append([task])
            if i < 2 and not pilot_day:
                pilot_day = task["day"]
            continue
        if ref.get("uncertain"):
            uncertain.append(task["day"])
            blocked = "unconfirmed_attempt"
            continue
        link = store.evaluate(settings, db, data, task, ref, rules, write=write)
        if i < 2:
            # Never expand solely on stored counts or the existing, unrelated 133 historical cases.
            if link["evidence"]:
                checked = store.evaluate(settings, db, data, task, ref, rules, verify=link)
                if checked != link:
                    raise ValueError("intraday_pilot_changed")
            if not link["counts"]["comparable"]:
                blocked = "pilot_not_comparable"
        links.append(link)
    return links, pending, uncertain, pilot_day, blocked


def _collect(settings, data, links, batches, report, origin, started, limits):
    client = _HighFrequency()
    provider = HistoryProvider(ThsIndexProvider(client), limits, origin, report["close_day"], independent=True)
    provider.deadline = started + limits.max_seconds
    client.http = controls._MeteredSession(client.http, provider, report["limits"]["max_http"])
    try:
        for task, in batches:
            provider.check_time()
            ref = _send(settings, provider, report["reserves"], task)
            # No database handle is alive during the request.
            with memory_database() as db:
                link = store.evaluate(settings, db, data, task, ref, report["rules"], write=True)
            links.append(link)
            if not link["counts"]["comparable"]:
                pilot = report["pilot_day"] is not None
                report.update(status="blocked" if pilot else "checkpoint",
                              reason="pilot_not_comparable" if pilot else "batch_not_comparable")
                break
            provider.check_time()
    except Paused as exc:
        report.update(status="blocked" if provider.overrun or provider.unknown else "checkpoint", reason=str(exc))
    except ServiceError as exc:
        report.update(status="provider_paused", reason=exc.category)
    except (KeyError, TypeError, ValueError) as exc:
        report.update(status="blocked", reason="quota_reserve" if str(exc).startswith("quota_reserve")
                      else "invalid_receipt_or_comparison")
    finally:
        if provider.overrun or provider.unknown:
            report["unconfirmed"].append(task["day"])
        report["actual"] = provider.summary() | dict(http_calls=client.http.calls)
        client.http.close()


def _pending(data, links):
    done = {link["batch"] for link in links if not link["prior"]}
    return [t["day"] for t in data["tasks"] if fingerprint(t) not in done]


def _execute(settings, version, digest, write, day, max_days, max_http, limits, origin, started):
    data = store.load(settings, version, digest)
    if day and day not in {t["day"] for t in data["tasks"]}:
        raise ValueError("unknown_intraday_day")
    rules = _rules()
    with memory_database() as db:
        links, pending, uncertain, pilot, block = _inventory(settings, db, data, rules, write)
    if pilot and day and pilot != day and any(t["day"] == day for t, in pending):
        block = block or "required_pilot_first"
    chosen = controls._select(pending, pilot or day, max_days, max_days, limits, max_http)
    now = datetime.now(CHINA)
    gate = ths_history.admission(settings, now)
    reserves = ths_history._reserves(settings, gate) if gate["ready"] else None
    if not gate["ready"] or data["source"]["report"]["through"] > gate["day"]:
        block = block or "daily_pending"
    elif update_due(origin, limits.max_seconds) or now.date() != origin.date():
        block = block or "scheduled_update_due"
    elif not chosen and any(not day or t["day"] == day for t, in pending):
        block = block or "call_or_cell_limit"
    if block or (day and day != pilot and pilot):
        chosen = []
    report = dict(
        contract=compare.CONTRACT, source=data["manifest"], source_version=version, rules=rules,
        limits=asdict(limits) | dict(max_days=max_days, max_http=max_http), registered_scope=data["scope"],
        close_day=gate["day"], closing_pending=gate["pending"], weekly_reserve_fraction=0.20,
        reserves=reserves, pilot_day=pilot, requested_day=day, unconfirmed=uncertain,
        work_remaining_before_run=controls._cost(pending), scheduled_upper=controls._cost(chosen),
        selected_days=[t["day"] for t, in chosen], first_batch=chosen[0][0]["codes"] if chosen else [],
        research_ready=False, replaces_minutes=False, blocked_by=block, status="running" if write else "plan",
    )
    if write:
        if block:
            report.update(status="blocked", reason=block)
        elif chosen:
            store.confirm(settings, data)
            _collect(settings, data, links, chosen, report, origin, started, limits)
    remaining = _pending(data, links)
    report.update(summary=store.summary(links), remaining_days=len(remaining), complete=not remaining)
    store.confirm(settings, data)
    if not write:
        return report
    if report["status"] == "running":
        report.update(status="checkpoint" if remaining else "processed")
    report["finished_at"] = utc_now()
    saved = report | dict(links=links, remaining=remaining)
    ref = write_object(settings, store._root(settings, "runs/" + version), saved)
    if data["reader"].json(ref) != saved:
        raise ValueError("intraday_readback_failed")
    return report | dict(receipt=ref)


def run(settings, version, manifest_sha256, *, write=False, day=None, max_days=1, max_http=None,
        max_cells=672_000, max_calls=None, max_seconds=300):
    options = dict(max_cells=max_cells, max_market_cells=max_cells, max_basic_cells=1, max_seconds=max_seconds,
                   max_calls=max_days if max_calls is None else max_calls)
    limits, _, http = controls._limits(max_days, max_days, max_http, options)
    origin, started = datetime.now(CHINA), monotonic()
    with ExitStack() if write else nullcontext() as stack:
        if write:
            if update_due(origin, limits.max_seconds):
                return dict(status="blocked", reason="scheduled_update_due")
            for lock in ("after_close.lock", "ths_indices_after_close.lock", "minute_crosscheck.lock",
                         "minute_intraday.lock"):
                stack.enter_context(exclusive_file_lock(within_root(settings.state, lock)))
        return _execute(settings, version, manifest_sha256, write, day, max_days, http, limits, origin, started)


def verify(settings, version, manifest_sha256, receipt_sha256):
    """Replay every comparison in the pinned run. Newer runs do not enlarge the verified scope."""
    if not re.fullmatch("[a-f0-9]{64}", receipt_sha256):
        raise ValueError("invalid_intraday_receipt_digest")
    data = store.load(settings, version, manifest_sha256)
    path = store._root(settings, f"runs/{version}/{receipt_sha256}.json")
    ref = dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=receipt_sha256)
    report = data["reader"].json(ref)
    rules = _rules()
    if (report["contract"] != compare.CONTRACT or report["source"] != data["manifest"]
            or report["source_version"] != version or report["registered_scope"] != data["scope"]
            or report["rules"] != rules or report["research_ready"] is not False
            or report["replaces_minutes"] is not False):
        raise ValueError("invalid_intraday_run")
    prior = {fingerprint(t): (t, r) for t, r in data["prior"]}
    tasks = {fingerprint(t): t for t in data["tasks"]}
    with memory_database() as db:
        for link in report["links"]:
            key = link["batch"]
            if link["prior"]:
                t, r = prior.pop(key)
            else:
                t = tasks.pop(key)
                r = store.cached(settings, t)
            if (link["receipt"] != r or
                    store.evaluate(settings, db, data, t, r, rules, prior=link["prior"], verify=link) != link):
                raise ValueError("intraday_replay_failed")
    remaining = _pending(data, report["links"])
    if (prior or report["remaining"] != remaining or report["remaining_days"] != len(remaining)
            or report["summary"] != store.summary(report["links"]) or report["complete"] is not (not remaining)):
        raise ValueError("invalid_intraday_totals")
    store.confirm(settings, data)
    return dict(status="verified", receipt=ref, summary=report["summary"], remaining_days=len(remaining),
                complete=not remaining, research_ready=False, replaces_minutes=False)
