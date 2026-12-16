"""Bounded newest-first minute history backfill, with persistent per-request and day checkpoints."""

from __future__ import annotations

import json
import os
import shutil
import time
from datetime import date, datetime, timezone
from pathlib import Path

from .infra.hashing import fingerprint
from .infra.artifacts import json_new, utc_now
from .infra.hashing import sha256
from .locking import LockHeldError, exclusive_file_lock
from .infra.publication import update_pointer, write_object
from .minute_catalog import index_day, partitions
from .minute_quality import SUSPENDED, publish_day, verify_partition
from .minute_release_policy import compatible_quality, replacement_issue, valid_checkpoint
from .minute_source import (
    DAILY_POST,
    KIND,
    METHODS,
    MinuteProvider,
    batches,
    build_plan,
    cached_raw,
    comparison_queries,
    day_reference,
    parameters,
    raw_folder,
    save_response,
)
from .provider import ProviderError
from .infra.publication import PublicationReader
from .request_control import BILLING_TIMEZONE, MARKET_MODULES, MODULE_METER_VERSION, RequestController, quota_module

START, END = "2013-01-01", "2026-11-27"
QUOTA = {"client_daily_limit", "supplier_daily_limit", "client_rate_limit", "client_cooldown", "rate_limit"}
TRANSIENT = {
    "network_or_timeout",
    "interface_exception",
    "response_size_limit",
    "minute_wire_decode_not_verifiable",
}
REVIEW = {
    "authentication",
    "permission",
    "tls_certificate",
    "sdk_version_requires_review",
    "unexpected_sdk_cache",
    "request_origin_blocked",
    "existing_sdk_cache_requires_review",
}


def job_folder(settings, start, end, size):
    if date.fromisoformat(start) > date.fromisoformat(end) or not 1 <= size <= 1000:
        raise ValueError("invalid_minute_job_range")
    return settings.reports / KIND / "jobs" / f"{start}_{end}_b{size}"


def _read_plan(settings, folder, start, end, size):
    ref = json.loads((folder / "plan.json").read_bytes())
    plan = PublicationReader(settings).json(ref)
    if (plan["from"], plan["through"], plan["batch_size"], plan["methods"]) != (start, end, size, METHODS):
        raise ValueError("minute_frozen_plan_mismatch")
    return ref, plan


def frozen_plan(settings, folder, start, end, size):
    pointer = folder / "plan.json"
    if pointer.exists():
        return _read_plan(settings, folder, start, end, size)
    p = build_plan(settings, start, end, size)
    sources = {}
    dates = {}
    for day, source in p["days"].items():
        key = fingerprint(source)
        dates[day] = key
        sources[key] = source
    p.update(days=dates, sources=sources)
    ref = write_object(settings, folder / "plans", p)
    json_new(pointer, ref)
    return ref, p


def describe(settings, start, end, size):
    folder = job_folder(settings, start, end, size)
    ref = folder / "plan.json"
    p = _read_plan(settings, folder, start, end, size)[1] if ref.exists() else build_plan(settings, start, end, size)
    return dict(
        requested=[start, end],
        sessions=len(p["days"]),
        first=min(p["days"]),
        last=max(p["days"]),
        months=len({d[:7] for d in p["days"]}),
        frequency="1m",
        methods=METHODS,
        batch_size=size,
        frozen_plan=str(ref) if ref.exists() else None,
    )


def state(folder, phase, **values):
    payload = dict(phase=phase, updated_at=utc_now(), pid=os.getpid(), **values)
    update_pointer(folder / "run.json", payload)
    if phase not in {"fetching", "validating"}:
        with (folder / "events.jsonl").open("a", encoding="utf8") as f:
            f.write(json.dumps(payload, ensure_ascii=False) + "\n")


def wait_until(until, *, control=None, category=None, module=None):
    while time.time() < until:
        if category == "client_daily_limit" and control is not None and module in MARKET_MODULES:
            if control.market_request_fits_today(module):
                return
        time.sleep(min(60, max(0, until - time.time())))


def runner_versions():
    modules = (
        "minute_job",
        "minute_supervisor",
        "minute_acceptance",
        "minute_source",
        "minute_quality",
        "minute_release_policy",
        "minute_catalog",
        "minute_completion",
        "minute_evidence",
        "provider",
        "request_control",
        "after_close_priority",
    )
    return {name: sha256(Path(__file__).with_name(name + ".py")) for name in modules}


def resume_recorded_wait(folder, previous, control=None):
    if previous.get("phase") != "waiting_quota":
        return
    if previous["category"] == "client_daily_limit" and previous.get("quota_meter") != MODULE_METER_VERSION:
        # A legacy shared-budget deadline cannot decide eligibility in a specific module.
        # Every new attempt still goes through the persistent ledger before network I/O.
        return
    until = datetime.fromisoformat(previous["resume_at"]).timestamp()
    if time.time() >= until:
        return
    state(
        folder,
        "waiting_quota",
        day=previous.get("day"),
        category=previous["category"],
        resume_at=previous["resume_at"],
        resumed_from_pid=previous["pid"],
        source_sha256=runner_versions(),
        quota_meter=previous.get("quota_meter"),
        quota_module=previous.get("quota_module"),
    )
    wait_until(until, control=control, category=previous["category"], module=previous.get("quota_module"))


class HistoryQuotaWait(ProviderError):
    def __init__(self, until, category, module):
        super().__init__("history_quota_wait")
        self.until, self.quota_category, self.module = until, category, module


class Backfill:
    def __init__(self, settings, folder, wait, *, admission_until=None):
        self.settings, self.folder, self.wait = settings, folder, wait
        self.control = RequestController(settings, admission_until=admission_until)
        self.admission_until = admission_until
        self.provider = None
        self.day = None
        self.unanswered_transfers = 0
        self.failed_families = {}
        self.auth_renewed = False
        self.rate_waits = 0
        self.resets_without_success = 0
        self.last_reset_day = None
        self.quota_path = folder / "quota_wait.json"
        self.held_quota = admission_until is not None and self.quota_path.is_file()
        if self.held_quota:
            saved = json.loads(self.quota_path.read_bytes())
            self.held_quota = saved.get("phase") == "waiting_quota" and saved.get("quota_meter") == MODULE_METER_VERSION
            if self.held_quota:
                self.rate_waits = saved["rate_waits"]
                self.resets_without_success = saved["resets_without_success"]
                self.last_reset_day = saved["last_reset_day"]
        self.attempt_folder = folder / "attempts"

    def close(self):
        if self.provider is not None:
            self.provider.__exit__(None, None, None)
            self.provider = None

    def yield_to_closing(self):
        lock = self.settings.reports / "closing_update_v1" / "update.lock"
        if not lock.is_file():
            return
        start = time.monotonic()
        announced = False
        while True:
            try:
                with exclusive_file_lock(lock):
                    return
            except RuntimeError:
                if self.admission_until is not None:
                    raise ProviderError("closing_job_active") from None
                if not self.wait or time.monotonic() - start > 12 * 3600:
                    raise ProviderError("closing_job_active") from None
                if not announced:
                    state(self.folder, "waiting_for_daily_job", day=self.day)
                    announced = True
                time.sleep(30)

    def pause(self, category, module):
        until = self.control.next_retry_at(category, module) + 1
        if category == "rate_limit":
            self.rate_waits += 1
            # Frequency, hotspot and service throttles do not establish daily volume exhaustion.
            backoff = min(1800, self.control.policy_for(module).cooldown_seconds * 2**min(self.rate_waits-1, 5))
            until = max(until, self.control.clock() + backoff + 1)
        if category in {"client_daily_limit", "supplier_daily_limit"}:
            day = datetime.fromtimestamp(self.control.clock(), BILLING_TIMEZONE).date().isoformat()
            if self.last_reset_day != day:
                self.resets_without_success += 1
                self.last_reset_day = day
            if self.resets_without_success > 3:
                raise ProviderError("repeated_quota_resets_without_progress")
            self.close()
        details = dict(
            day=self.day,
            category=category,
            quota_meter=MODULE_METER_VERSION,
            quota_module=module,
            resume_at=datetime.fromtimestamp(until, timezone.utc).isoformat(),
            rate_waits=self.rate_waits,
            resets_without_success=self.resets_without_success,
            last_reset_day=self.last_reset_day,
        )
        if self.admission_until is not None:
            update_pointer(self.quota_path, dict(phase="waiting_quota", **details))
            self.held_quota = True
        state(self.folder, "waiting_quota", **details)
        if not self.wait:
            raise ProviderError(category)
        if self.admission_until is not None and (until >= self.admission_until or until - self.control.clock() > 30):
            # A long sleep belongs to the supervisor, never the shared minute writer.
            raise HistoryQuotaWait(until, category, module)
        wait_until(until, control=self.control, category=category, module=module)

    def check_priority(self):
        if self.admission_until is None:
            return
        if self.control.clock() >= self.admission_until:
            raise ProviderError("history_billing_day_ended")
        lock = self.settings.state / "after_close.lock"
        if lock.is_file():
            try:
                with exclusive_file_lock(lock):
                    pass
            except LockHeldError:
                raise ProviderError("closing_job_active") from None

    def request(self, method, params):
        refs, missing = self._request_group(method, params)
        self.failed_families[method] = self.failed_families.get(method, 0) + 1 if not refs else 0
        if self.failed_families[method] >= 3:
            raise ProviderError("multiple_independent_groups_unavailable")
        return refs, missing

    def _request_group(self, method, params):
        self.check_priority()
        found = cached_raw(self.settings, method, params)
        if found:
            return [found], set()
        key = fingerprint([method, params])
        if method == METHODS["post"]:
            from .minute_post_repair import REQUEST_KEY, repair

            # The independently received batch is deliberately outside the original raw tree.
            # Recheck its exact frozen parent, coverage, response and hashes before reuse.
            if key == REQUEST_KEY:
                supplement = repair(self.settings, write=False)
                if supplement.get("receipt"):
                    if supplement["phase"] != "candidate_verified" or supplement.get("unresolved"):
                        raise ValueError("unresolved_post_repair_requires_review")
                    return [supplement["receipt"]], set()
        tracker = self.attempt_folder / (key + ".json")
        failures = json.loads(tracker.read_bytes()) if tracker.exists() else []
        limit = 3
        # A later scheduled restart may probe an exhausted group once after each longer delay.
        if 3 <= len(failures) < 6:
            delay = (900, 3600, 21600)[len(failures) - 3]
            if time.time() - datetime.fromisoformat(failures[-1]["at"]).timestamp() >= delay:
                limit = len(failures) + 1
        while len(failures) < limit:
            try:
                self.check_priority()
                if method == DAILY_POST:
                    self.yield_to_closing()
                if self.provider is None:
                    provider = MinuteProvider(self.settings)
                    if self.admission_until is not None:
                        provider._control = self.control
                    self.provider = provider.__enter__()
                    auth = [
                        {k: t[k] for k in ("request_id", "request_body_bytes", "response_body_bytes")}
                        for t in self.provider.transfer_metrics()
                        if t["kind"] == "authentication"
                    ]
                    state(self.folder, "authenticated", day=self.day, transfers=auth)
                ref = save_response(self.settings, self.provider, method, params)
                self.unanswered_transfers = 0
                self.rate_waits = 0
                self.resets_without_success = 0
                self.last_reset_day = None
                if self.held_quota:
                    update_pointer(self.quota_path, dict(phase="cleared", at=utc_now()))
                    self.held_quota = False
                self.auth_renewed = False
                return [ref], set()
            except ProviderError as exc:
                category = exc.category
                if category in QUOTA:
                    self.pause(category, quota_module(method) if self.provider is not None else "other")
                    continue
                if category == "authentication" and self.provider is not None and not self.auth_renewed:
                    self.close()
                    self.auth_renewed = True
                    continue
                if category not in TRANSIENT:
                    raise
                metrics = getattr(self.provider, "last_metrics", {}) or {}
                returned = metrics.get("response_body_bytes", 0)
                ids = [t["request_id"] for t in metrics.get("responses", [])]
                evidence = dict(category=category, response_body_bytes=returned, transfer_ids=ids)
                failures.append(dict(at=utc_now(), **evidence))
                update_pointer(tracker, failures)
                state(
                    self.folder,
                    "request_failure",
                    day=self.day,
                    method=method,
                    request_key=key,
                    params=params,
                    **evidence,
                    attempt=len(failures),
                    symbols=len(params["symbol"]),
                )
                self.unanswered_transfers = (
                    self.unanswered_transfers + 1 if not returned and category == "network_or_timeout" else 0
                )
                if self.unanswered_transfers >= 6:
                    raise ProviderError("repeated_service_failure") from None
                if len(failures) < limit:
                    time.sleep(3 * len(failures))
        # An isolated rejected group can still contain good stocks. Split bounded groups to at most 16 leaves.
        symbols = params["symbol"]
        if len(symbols) > 32:
            middle = len(symbols) // 2
            left, lfailed = self._request_group(method, dict(params, symbol=symbols[:middle]))
            right, rfailed = self._request_group(method, dict(params, symbol=symbols[middle:]))
            return left + right, lfailed | rfailed
        return [], set(symbols)


def run(settings, start=START, end=END, size=512, *, wait=False, max_days=None, retry_failed=False,
        preserve_partial=False):
    options = dict(wait=wait, max_days=max_days, retry_failed=retry_failed)
    if (start, end) != (START, END):
        return _run_pass(settings, start, end, size, preserve_partial=preserve_partial, **options)
    from .minute_supervisor import supervise

    return supervise(settings, start, end, size, preserve_partial=preserve_partial, **options)


def finish_history(settings, folder, plan_ref, plan, *, automatic):
    from .minute_completion import finalize

    repair = folder / "automatic_repair.json"
    reader = PublicationReader(settings)
    if repair.is_file():
        repair_ref = json.loads(repair.read_bytes())
        scope = reader.json(repair_ref)
        if scope["plan"] != plan_ref or any(
            json.loads((folder / "days" / (day + ".json")).read_bytes()).get("automatic_repair") != repair_ref
            for day in scope["days"]
        ):
            raise ValueError("minute_automatic_repair_incomplete")
    if automatic and not repair.exists():
        affected = []
        for day in plan["days"]:
            saved = json.loads((folder / "days" / (day + ".json")).read_bytes())
            stats = reader.json(saved["publication"])["statistics"]
            if saved.get("daily_comparison_failed") or any(
                v["coverage"].get("request_failed") for v in stats.values()
            ):
                affected.append(day)
        if affected:
            ref = write_object(settings, folder / "repair_plans", dict(plan=plan_ref, days=sorted(affected)))
            json_new(repair, ref)
            state(folder, "repair_pending", dates=len(affected), repair_plan=ref)
            return dict(phase="repair_pending", dates=len(affected), repair_plan=ref)
    state(folder, "checking_full_history", processed=len(plan["days"]))
    report = finalize(settings, folder, plan_ref, plan)
    result = dict(phase=report["phase"], processed=len(plan["days"]), remaining=0, report=report["report"])
    state(folder, **result)
    return result


def _repair_scope(settings, folder, plan_ref, plan, automatic):
    pointer = folder / "automatic_repair.json"
    if not automatic or not pointer.is_file():
        return None, set()
    ref = json.loads(pointer.read_bytes())
    repair = PublicationReader(settings).json(ref)
    if repair["plan"] != plan_ref or not set(repair["days"]) <= set(plan["days"]):
        raise ValueError("minute_automatic_repair_plan_mismatch")
    return ref, set(repair["days"])


def resume_days(reader, folder, plan_ref, plan, existing, *, retry_failed=False, repair_ref=None, repair_days=()):
    """Check every current partition before allocating transport, including explicit retry days."""
    finished = set()
    for day, current in sorted(existing.items(), reverse=True):
        record = reader.json(current["ref"])
        if (day not in plan["days"] or record.get("trade_date") != day
                or record["inputs"]["source"] != plan["sources"][plan["days"][day]]):
            return finished, [], (day, "minute_checkpoint_source_mismatch")
        if record["version"] != current["version"]:
            return finished, [], (day, "minute_catalog_version_mismatch")
        checkpoint = folder / "days" / (day + ".json")
        if checkpoint.is_file():
            saved = json.loads(checkpoint.read_bytes())
            if saved["plan"] != plan_ref or saved["publication"] != current["ref"]:
                return finished, [], (day, "minute_checkpoint_publication_mismatch")
            if not valid_checkpoint(saved, record):
                return finished, [], (day, "minute_checkpoint_quality_mismatch")
            retry = retry_failed and (
                saved.get("daily_comparison_failed")
                or any(v["coverage"].get("request_failed") for v in current["statistics"].values())
            )
            if not retry and not (day in repair_days and saved.get("automatic_repair") != repair_ref):
                finished.add(day)
                continue
        # Another plan may already have published the day. Never fetch against a foreign
        # roster, unknown producer or manual revision merely because our checkpoint is absent.
        if not compatible_quality(record):
            return finished, [], (day, "minute_implementation_requires_review")
        if record["inputs"].get("opening_review"):
            return finished, [], (day, "minute_opening_review_requires_revalidation")
    for checkpoint in (folder / "days").glob("*.json"):
        if checkpoint.stem not in existing:
            return finished, [], (checkpoint.stem, "minute_checkpoint_missing_index")
    return finished, sorted(set(plan["days"]) - finished, reverse=True), None


def preflight(settings, start=START, end=END, size=512, *, retry_failed=False):
    """Inspect the next pass over an existing plan without creating files or a provider."""
    folder = job_folder(settings, start, end, size)
    if not (folder / "plan.json").is_file():
        return dict(phase="needs_review", category="minute_frozen_plan_missing")
    plan_ref, plan = _read_plan(settings, folder, start, end, size)
    automatic = (start, end) == (START, END) and not retry_failed
    repair_ref, repair_days = _repair_scope(settings, folder, plan_ref, plan, automatic)
    current = {p["day"]: p for p in partitions(settings, start, end)}
    finished, dates, issue = resume_days(
        PublicationReader(settings), folder, plan_ref, plan, current,
        retry_failed=retry_failed, repair_ref=repair_ref, repair_days=repair_days,
    )
    if (current != {p["day"]: p for p in partitions(settings, start, end)}
            or _read_plan(settings, folder, start, end, size)[0] != plan_ref
            or _repair_scope(settings, folder, plan_ref, plan, automatic)[0] != repair_ref):
        return dict(phase="needs_review", category="minute_plan_changed_during_check")
    summary = dict(sessions=len(plan["days"]), indexed=len(current), plan_sha256=plan_ref["sha256"])
    if issue:
        return dict(**summary, phase="needs_review", day=issue[0], category=issue[1])
    return dict(**summary, phase="checked", skipped=len(finished), pending=len(dates),
                next_day=dates[0] if dates else None, retrying_indexed=len(set(dates).intersection(current)))


def _pause_for_review(folder, day, category):
    result = dict(phase="needs_review", day=day, category=category)
    state(folder, **result)
    return result


def _run_pass(settings, start, end, size, *, wait, max_days, retry_failed, admission_until=None,
              preserve_partial=False):
    folder = job_folder(settings, start, end, size)
    folder.mkdir(parents=True, exist_ok=True)
    for part in ("days", "attempts"):
        (folder / part).mkdir(exist_ok=True)
    with exclusive_file_lock(settings.state / (KIND + ".lock"), timeout=0.5):
        last_state = folder / "run.json"
        if last_state.exists() and not retry_failed:
            last = json.loads(last_state.read_bytes())
            if (
                last.get("phase") == "interrupted"
                and last.get("category") in REVIEW
                and last.get("config_mtime_ns") == settings.config_path.stat().st_mtime_ns
            ):
                return dict(phase="needs_review", category=last["category"], day=last.get("day"))
            if wait and admission_until is None:
                resume_recorded_wait(folder, last, RequestController(settings))
        plan_ref, plan = frozen_plan(settings, folder, start, end, size)
        automatic = (start, end) == (START, END) and wait and max_days is None and not retry_failed
        repair_ref, repair_days = _repair_scope(settings, folder, plan_ref, plan, automatic)
        existing = {p["day"]: p for p in partitions(settings, start, end)}
        reader = PublicationReader(settings)
        finished, dates, review = resume_days(
            reader, folder, plan_ref, plan, existing,
            retry_failed=retry_failed, repair_ref=repair_ref, repair_days=repair_days,
        )
        if review:
            return _pause_for_review(folder, *review)
        if not dates:
            if (start, end) == (START, END):
                return finish_history(settings, folder, plan_ref, plan, automatic=automatic)
            return dict(phase="window_complete", processed=len(finished), remaining=0)
        calendar = sorted(plan["days"])
        successor = dict(zip(calendar, calendar[1:]))
        worker = Backfill(settings, folder, wait, admission_until=admission_until)
        if retry_failed:
            worker.attempt_folder = folder / "repair_attempts" / str(time.time_ns())
            worker.attempt_folder.mkdir(parents=True)
        elif repair_ref:
            worker.attempt_folder = folder / "repair_attempts" / repair_ref["sha256"]
            worker.attempt_folder.mkdir(parents=True, exist_ok=True)
        month = None
        processed = 0
        state(folder, "started", plan=plan_ref, remaining=len(dates), source_sha256=runner_versions())
        try:
            for day in dates:
                worker.day = day
                worker.check_priority()
                source = plan["sources"][plan["days"][day]]
                if shutil.disk_usage(settings.warehouse).free < 2_000_000_000:
                    raise OSError("insufficient_minute_disk_headroom")
                if month != day[:7]:
                    worker.close()
                    month = day[:7]
                    monthly = {
                        d: plan["sources"][sid] for d, sid in plan["days"].items() if d.startswith(month)
                    }
                    compare_queries = comparison_queries(settings, monthly, size)
                    comparisons = []
                    comparison_failed = set()
                    state(folder, "fetching", day=day, method=DAILY_POST)
                    for q in compare_queries:
                        refs, missing = worker.request(DAILY_POST, q)
                        comparisons.extend(refs)
                        comparison_failed.update(missing)
                ref = None
                if day in existing:
                    saved = PublicationReader(settings).json(existing[day]["ref"])
                    if (
                        saved["inputs"]["source"] == source
                        and not any(saved["inputs"]["failed"].values())
                        and saved["inputs"]["daily_post"] == comparisons
                    ):
                        ref, result = existing[day]["ref"], verify_partition(settings, saved)
                if ref is None:
                    f = day_reference(settings, day, source)
                    groups = batches(f, size)
                    records: dict[str, list[dict]] = {k: [] for k in METHODS}
                    failed: dict[str, set[str]] = {k: set() for k in METHODS}
                    for i, group in enumerate(groups):
                        for adj, method in METHODS.items():
                            state(folder, "fetching", day=day, method=method, group=i + 1, groups=len(groups))
                            refs, missing = worker.request(method, parameters(method, group, day))
                            records[adj].extend(refs)
                            failed[adj].update(missing)
                    state(folder, "validating", day=day)
                    worker.check_priority()
                    ref, result = publish_day(settings, day, source, f, records, comparisons, failed)
                previous_ref = existing.get(day, {}).get('ref')
                if previous_ref and previous_ref != ref:
                    issue = replacement_issue(reader, reader.json(previous_ref), result)
                    if issue:
                        return _pause_for_review(folder, day, issue)
                if preserve_partial and previous_ref and previous_ref != ref:
                    from .minute_acceptance import inspect_publication

                    roster = day_reference(settings, day, source)
                    checked = inspect_publication(settings, day, roster, {'ref': ref, 'version': result['version']})
                    if not checked['complete']:
                        return dict(phase='prior_publication_preserved', day=day)
                index_day(settings, ref, result, expected_ref=previous_ref)
                existing[day] = dict(ref=ref, statistics=result["statistics"])
                next_day = successor.get(day)
                pair = None
                if next_day in existing:
                    from .minute_evidence import compare_closes

                    pair = write_object(
                        settings,
                        folder / "return_checks",
                        compare_closes(settings, ref, existing[next_day]["ref"]),
                    )
                day_checkpoint = folder / "days" / (day + ".json")
                prior = json.loads(day_checkpoint.read_bytes()) if day_checkpoint.is_file() else {}
                update_pointer(
                    day_checkpoint,
                    dict(
                        plan=plan_ref,
                        publication=ref,
                        quality_sha256=result["inputs"]["quality_sha256"],
                        next_session_check=pair,
                        daily_comparison_failed=sorted(comparison_failed),
                        automatic_repair=repair_ref if day in repair_days else prior.get("automatic_repair"),
                    ),
                )
                finished.add(day)
                processed += 1
                state(
                    folder,
                    "day_indexed",
                    day=day,
                    processed=len(finished),
                    remaining=len(dates) - processed,
                    statistics=result["statistics"],
                    manifest=ref,
                )
                if max_days and processed >= max_days:
                    break
            unresolved = any(
                key not in SUSPENDED | {"accepted"}
                for p in existing.values()
                for stat in p["statistics"].values()
                for key in stat["coverage"]
            )
            phase = (
                ("finished_with_gaps" if unresolved else "finished")
                if len(finished) == len(plan["days"])
                else "window_complete"
            )
            if len(finished) == len(plan["days"]) and (start, end) == (START, END):
                return finish_history(settings, folder, plan_ref, plan, automatic=automatic)
            state(folder, phase, processed=len(finished), remaining=len(plan["days"]) - len(finished))
            return dict(phase=phase, processed=len(finished), remaining=len(plan["days"]) - len(finished))
        except Exception as exc:
            if not (isinstance(exc, ProviderError) and exc.category in QUOTA | {
                "history_quota_wait", "history_billing_day_ended", "closing_job_active",
            }):
                state(
                    folder,
                    "interrupted",
                    day=worker.day,
                    category=exc.category if isinstance(exc, ProviderError) else type(exc).__name__,
                    config_mtime_ns=settings.config_path.stat().st_mtime_ns,
                )
            raise
        finally:
            worker.close()


def status(settings, start=START, end=END, size=512):
    folder = job_folder(settings, start, end, size)
    result = describe(settings, start, end, size)
    selected = partitions(settings, start, end)
    result["indexed_days"] = len(selected)
    result["remaining_days"] = result["sessions"] - len(selected)
    result["indexed_range"] = [selected[-1]["day"], selected[0]["day"]] if selected else []
    result["counts"] = {}
    for adj in METHODS:
        rows = [p["statistics"][adj] for p in selected]
        reasons: dict[str, int] = {}
        for r in rows:
            for name, n in r["coverage"].items():
                reasons[name] = reasons.get(name, 0) + n
        result["counts"][adj] = dict(
            rows=sum(r["rows"] for r in rows),
            security_days=sum(r["securities"] for r in rows),
            verified_share_days=sum(r["shares_verified"] for r in rows),
            verified_cny_days=sum(r["cny_verified"] for r in rows),
            raw_rows_in_indexed_days=sum(r["raw_rows"] for r in rows),
            coverage=reasons,
        )
    plan = _read_plan(settings, folder, start, end, size)[1] if (folder / "plan.json").is_file() else None
    registered = {p["day"] for p in selected}
    if plan:
        result["next_unindexed_day"] = max(set(plan["days"]) - registered, default=None)
        result["unexpected_indexed_days"] = sorted(registered - set(plan["days"]))
        result["remaining_days"] = len(set(plan["days"]) - registered)
    if (folder / "transfer_admission.json").is_file():
        result["transfer_admission"] = json.loads((folder / "transfer_admission.json").read_bytes())
    if (folder / "run.json").exists():
        result["worker"] = json.loads((folder / "run.json").read_bytes())
        # A close gate names the current session, which can be outside the frozen history.
        # Never index plan["days"] by that date; show the partial history day separately.
        day = result["worker"].get("day")
        if result["worker"].get("phase") == "waiting_for_close":
            day = result.get("next_unindexed_day")
        if plan and day in plan["days"] and day not in registered:
            source = plan["sources"][plan["days"][day]]
            groups = batches(day_reference(settings, day, source), size)
            acquired = {}
            for adj, method in METHODS.items():
                files = [
                    raw_folder(settings, method, parameters(method, g, day)) / "receipt.json" for g in groups
                ]
                completed = [json.loads(f.read_bytes()) for f in files if f.is_file()]
                acquired[adj] = dict(
                    whole_groups=len(completed),
                    expected_groups=len(groups),
                    raw_rows=sum(r["rows"] for r in completed),
                )
            result["raw_in_progress"] = dict(day=day, adjustments=acquired)
    cap = folder / "capacity.json"
    if cap.exists():
        result["capacity_reference"] = json.loads(cap.read_bytes())
    complete = folder / "completion" / "current.json"
    if complete.exists():
        result["completion"] = json.loads(complete.read_bytes())
    return result
