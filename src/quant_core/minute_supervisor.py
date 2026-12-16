"""历史下载的进程协调。所有跨批次的等待均在分钟写锁外。"""

from datetime import datetime, timedelta
import json
import os
import time

import duckdb

from . import minute_job as job
from .after_close_priority import minute_transfer_admission
from .infra.artifacts import utc_now
from .infra.publication import update_pointer
from .locking import LockHeldError, exclusive_file_lock
from .provider import ProviderError
from .request_control import BILLING_TIMEZONE, MODULE_METER_VERSION, RequestController


SERVICE_DELAYS = (900, 3600, 21600)
RECOVERABLE = {"repeated_service_failure", "network_or_timeout"}


def _now():
    return datetime.now(BILLING_TIMEZONE)


def _saved(folder):
    path = folder / "run.json"
    return json.loads(path.read_bytes()) if path.is_file() else {}


def _resume_quota(settings, folder, saved, wait):
    pointer = folder / "quota_wait.json"
    quota = json.loads(pointer.read_bytes()) if pointer.is_file() else saved
    if quota.get("phase") != "waiting_quota" or quota.get("quota_meter") != MODULE_METER_VERSION:
        return None
    until = datetime.fromisoformat(quota["resume_at"]).timestamp()
    if until <= time.time():
        return None
    if not wait:
        return quota
    details = {k: quota[k] for k in ("day", "category", "resume_at", "quota_module", "quota_meter")}
    job.state(folder, "waiting_quota", **details, next_check_at=quota["resume_at"])
    job.wait_until(until, control=RequestController(settings, admission_until=until),
                   category=quota["category"], module=quota["quota_module"])
    return None


def _close_busy(settings):
    path = settings.state / "after_close.lock"
    if not path.is_file():
        return False
    try:
        with exclusive_file_lock(path):
            return False
    except LockHeldError:
        return True


def _waiting(folder, check, next_day, *, wait):
    # Keep the live heartbeat fresh without appending a duplicate event each minute.
    previous = _saved(folder)
    payload = dict(**check, next_day=next_day,
                   next_check_at=(_now() + timedelta(seconds=60)).isoformat() if wait else None)
    if (previous.get("phase") == "waiting_for_close" and previous.get("day") == check["day"]
            and previous.get("pending") == check["pending"] and previous.get("pid") == os.getpid()):
        update_pointer(folder / "run.json", dict(phase="waiting_for_close", pid=os.getpid(), updated_at=utc_now(), **payload))
    else:
        job.state(folder, "waiting_for_close", **payload)
    return dict(phase="waiting_for_close", **payload)


def supervise(settings, start, end, size, *, wait, max_days, retry_failed, preserve_partial=False):
    folder = job.job_folder(settings, start, end, size)
    folder.mkdir(parents=True, exist_ok=True)
    with exclusive_file_lock(folder / "supervisor.lock", timeout=0.5):
        saved = _saved(folder)
        if (not retry_failed and saved.get("phase") == "interrupted" and saved.get("category") in job.REVIEW
                and saved.get("config_mtime_ns") == settings.config_path.stat().st_mtime_ns):
            return dict(phase="needs_review", category=saved["category"], day=saved.get("day"))
        pending = _resume_quota(settings, folder, saved, wait)
        if pending:
            return pending
        failures = 0
        failed_day = None
        if saved.get("phase") == "waiting_for_service":
            failures = int(saved["attempt"])
            failed_day = saved.get("day")
            resume = datetime.fromisoformat(saved["resume_at"]).timestamp()
            if resume > time.time():
                if not wait:
                    return saved
                job.state(folder, "waiting_for_service", day=failed_day, category=saved["category"],
                          resume_at=saved["resume_at"], next_check_at=saved["resume_at"], attempt=failures)
                job.wait_until(resume)
        while True:
            now = _now()
            check = minute_transfer_admission(settings, now)
            if check["ready"] and _close_busy(settings):
                check.update(ready=False, pending=["盘后更新正在运行"])
            update_pointer(folder / "transfer_admission.json", check)
            if not check["ready"]:
                next_day = None
                if (folder / "plan.json").is_file():
                    plan = job._read_plan(settings, folder, start, end, size)[1]
                    try:
                        registered = {p["day"] for p in job.partitions(settings, start, end)}
                    except (duckdb.IOException, LockHeldError):
                        # Showing the next gap is optional while an evening writer has the catalog.
                        pass
                    else:
                        next_day = max(set(plan["days"]) - registered, default=None)
                result = _waiting(folder, check, next_day, wait=wait)
                if not wait:
                    return result
                time.sleep(60)
                continue
            until = datetime.fromisoformat(check["until"]).timestamp()
            if until <= time.time():
                continue
            try:
                result = job._run_pass(settings, start, end, size, wait=wait, max_days=max_days,
                                       retry_failed=retry_failed, preserve_partial=preserve_partial,
                                       admission_until=until)
                if result["phase"] != "repair_pending":
                    return result
            except job.HistoryQuotaWait as exc:
                if not wait or max_days is not None:
                    return _saved(folder)
                job.wait_until(exc.until, control=RequestController(settings, admission_until=until),
                               category=exc.quota_category, module=exc.module)
            except LockHeldError:
                if not wait or max_days is not None:
                    raise
                _waiting(folder, check | dict(ready=False, pending=["分钟写入正在运行"]), None, wait=True)
                time.sleep(60)
            except ProviderError as exc:
                # Never extend a bounded pilot after a partial pass. Authentication,
                # schema, permission and data failures are not transport outages.
                if not wait or max_days is not None:
                    raise
                if exc.category == "history_billing_day_ended":
                    continue
                if exc.category == "closing_job_active":
                    _waiting(folder, check | dict(ready=False, pending=["盘后更新正在运行"]), None, wait=True)
                    time.sleep(60)
                    continue
                if exc.category not in RECOVERABLE:
                    raise
                day = _saved(folder).get("day")
                if day != failed_day:
                    failures, failed_day = 0, day
                if failures >= len(SERVICE_DELAYS):
                    raise
                wake = _now() + timedelta(seconds=SERVICE_DELAYS[failures])
                failures += 1
                job.state(folder, "waiting_for_service", day=day, category=exc.category,
                          resume_at=wake.isoformat(), next_check_at=wake.isoformat(), attempt=failures)
                job.wait_until(wake.timestamp())
