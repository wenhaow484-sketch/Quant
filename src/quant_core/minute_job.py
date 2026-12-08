"""Bounded newest-first minute history backfill, with persistent per-request and day checkpoints."""

from __future__ import annotations

import json
import os
import shutil
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .bulk_month import fingerprint
from .lake import json_new, sha256, utc_now
from .locking import exclusive_file_lock
from .market_factor_store import update_pointer, write_object
from .minute_catalog import index_day, partitions
from .minute_quality import QUALITY_SHA, SUSPENDED, publish_day, verify_partition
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
from .published_experiments import PublicationReader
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


def frozen_plan(settings, folder, start, end, size):
    pointer = folder / "plan.json"
    reader = PublicationReader(settings)
    if pointer.exists():
        ref = json.loads(pointer.read_bytes())
        p = reader.json(ref)
        if (p["from"], p["through"], p["batch_size"], p["methods"]) != (start, end, size, METHODS):
            raise ValueError("minute_frozen_plan_mismatch")
        return ref, p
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
    p = (
        PublicationReader(settings).json(json.loads(ref.read_bytes()))
        if ref.exists()
        else build_plan(settings, start, end, size)
    )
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
        "minute_source",
        "minute_quality",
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
        if category == "client_daily_limit":
            self.resets_without_success += 1
            if self.resets_without_success > 3:
                raise ProviderError("repeated_quota_resets_without_progress")
            self.close()
        state(
            self.folder,
            "waiting_quota",
            day=self.day,
            category=category,
            quota_meter=MODULE_METER_VERSION,
            quota_module=module,
            resume_at=datetime.fromtimestamp(until, timezone.utc).isoformat(),
        )
        if not self.wait:
            raise ProviderError(category)
        if self.admission_until is not None and until >= self.admission_until:
            raise HistoryQuotaWait(self.admission_until, category, module)
        wait_until(until, control=self.control, category=category, module=module)

    def request(self, method, params):
        refs, missing = self._request_group(method, params)
        self.failed_families[method] = self.failed_families.get(method, 0) + 1 if not refs else 0
        if self.failed_families[method] >= 3:
            raise ProviderError("multiple_independent_groups_unavailable")
        return refs, missing

    def _request_group(self, method, params):
        found = cached_raw(self.settings, method, params)
        if found:
            return [found], set()
        key = fingerprint([method, params])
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
    from .after_close_priority import history_admission

    folder = job_folder(settings, start, end, size)
    folder.mkdir(parents=True, exist_ok=True)
    previous = None
    # Wait outside the shared minute writer lock so the evening job can publish.
    with exclusive_file_lock(folder / "supervisor.lock", timeout=0.5):
        checkpoint = folder / "run.json"
        if checkpoint.is_file() and not retry_failed:
            saved = json.loads(checkpoint.read_bytes())
            if (saved.get("phase") == "interrupted" and saved.get("category") in REVIEW and
                    saved.get("config_mtime_ns") == settings.config_path.stat().st_mtime_ns):
                return dict(phase="needs_review", category=saved["category"], day=saved.get("day"))
        while True:
            now = datetime.now(BILLING_TIMEZONE)
            check = history_admission(settings, now)
            if not check["ready"]:
                if check != previous:
                    state(folder, "waiting_for_close", **check)
                if not wait:
                    return dict(phase="waiting_for_close", **check)
                previous = check
                time.sleep(60)
                continue
            previous = None
            until = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            try:
                result = _run_pass(settings, start, end, size, admission_until=until, **options)
                if result["phase"] != "repair_pending":
                    return result
            except HistoryQuotaWait as exc:
                wait_until(exc.until, control=RequestController(settings), category=exc.quota_category,
                           module=exc.module)
            except ProviderError as exc:
                if not wait or exc.category != "history_billing_day_ended":
                    raise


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
        repair_ref = None
        repair_days = set()
        if automatic and (folder / "automatic_repair.json").is_file():
            repair_ref = json.loads((folder / "automatic_repair.json").read_bytes())
            repair = PublicationReader(settings).json(repair_ref)
            if repair["plan"] != plan_ref or not set(repair["days"]) <= set(plan["days"]):
                raise ValueError("minute_automatic_repair_plan_mismatch")
            repair_days = set(repair["days"])
        existing = {p["day"]: p for p in partitions(settings, start, end)}
        finished = set()
        for checkpoint in (folder / "days").glob("*.json"):
            saved = json.loads(checkpoint.read_bytes())
            current = existing.get(checkpoint.stem)
            if (
                current
                and saved["plan"] == plan_ref
                and saved["publication"] == current["ref"]
                and saved.get("quality_sha256") == QUALITY_SHA
                and not (checkpoint.stem in repair_days and saved.get("automatic_repair") != repair_ref)
                and not (
                    retry_failed
                    and (
                        saved.get("daily_comparison_failed")
                        or any(v["coverage"].get("request_failed") for v in current["statistics"].values())
                    )
                )
            ):
                PublicationReader(settings).json(current["ref"])
                finished.add(checkpoint.stem)
        dates = sorted(set(plan["days"]) - finished, reverse=True)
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
                        if saved["inputs"].get("quality_sha256") == QUALITY_SHA:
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
                    ref, result = publish_day(settings, day, source, f, records, comparisons, failed)
                previous_ref = existing.get(day, {}).get('ref')
                if preserve_partial and previous_ref and previous_ref != ref:
                    from .minute_acceptance import inspect_publication

                    roster = day_reference(settings, day, source)
                    checked = inspect_publication(settings, day, roster, {'ref': ref, 'version': result['version']})
                    if not checked['complete']:
                        return dict(phase='prior_publication_preserved', day=day)
                    index_day(settings, ref, result, expected_ref=previous_ref)
                else:
                    index_day(settings, ref, result)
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
                        quality_sha256=QUALITY_SHA,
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
            if not (isinstance(exc, ProviderError) and exc.category in QUOTA | {"history_quota_wait", "history_billing_day_ended"}):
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
    if (folder / "run.json").exists():
        result["worker"] = json.loads((folder / "run.json").read_bytes())
        day = result["worker"].get("day")
        if day and day not in {p["day"] for p in selected}:
            plan = PublicationReader(settings).json(json.loads((folder / "plan.json").read_bytes()))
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
