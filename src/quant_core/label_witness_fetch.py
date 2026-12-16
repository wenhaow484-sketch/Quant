"""受控补取 Q-018 跨月见证。仅使用预先审核的固定查询，无自动失败重试。"""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import datetime
import json

from .forward_inputs import ForwardProvider
from .infra.artifacts import json_new, utc_now
from .infra.config import within_root
from .infra.publication import PublicationReader
from .label_witness import (
    CAP,
    FIRST,
    KIND,
    LAST,
    LIMITS,
    MAX_BATCHES,
    METHOD,
    cached_windows,
    isolated,
    read_window,
    scope,
)
from .lake import Lake
from .locking import LockHeldError, exclusive_file_lock
from .provider import ProviderError
from .request_control import BILLING_TIMEZONE, RequestController, RequestControlError, load_request_policy


def _folder(settings, plan):
    return within_root(settings.reports, f"{KIND}/{plan['id']}")


def attempts(settings, plan):
    records = []
    for path in sorted((_folder(settings, plan) / "attempts").glob("*.json")):
        item = json.loads(path.read_bytes())
        if (
            item["plan"] != plan["id"]
            or item["kind"] not in LIMITS
            or (item["kind"] == "business" and item["key"] not in plan["requests"])
        ):
            raise ValueError("补证传输检查点与固定计划不符")
        records.append(item)
    if len({r["transfer"] for r in records}) != len(records):
        raise ValueError("补证传输登记重复")
    for kind, limit in LIMITS.items():
        serials = sorted(r["number"] for r in records if r["kind"] == kind)
        if serials != list(range(1, len(serials) + 1)) or len(serials) > limit:
            raise ValueError("补证传输编号不完整或超限")
    return records


def pending_summary(plan, found, records):
    if any(
        not any(r["key"] == k and r["transfer"] == meta["transfer_id"] for r in records)
        for k, (_, meta) in found.items()
    ):
        raise ValueError("补证目录与传输检查点不一致")
    sent = Counter(r["key"] for r in records if r["kind"] == "business")
    used = Counter(r["kind"] for r in records)
    pending = set(plan["requests"]) - found.keys()
    return dict(
        kind=KIND,
        plan_id=plan["id"],
        baseline=plan["baseline"],
        start=FIRST,
        end=LAST,
        symbols=sum(len(q["symbol"]) for q in plan["requests"].values()),
        target_labels=plan["missing"],
        batches=len(plan["requests"]),
        received=len(found),
        next_batches=len(pending),
        uncertain_or_failed=len(pending & sent.keys()),
        requests_remaining={k: v - used[k] for k, v in LIMITS.items()},
        response_cap_bytes=CAP,
        account_reserve_bytes=512 * 1024**2,
        ready_for_build=not pending,
    )


def _admission(now):
    # 北京时间白天 15 点前结束，提前留出 60 秒。即使任务跨日也必须重新准入。
    local = now.astimezone(BILLING_TIMEZONE)
    until = local.replace(hour=14, minute=59, second=0, microsecond=0)
    if local >= until:
        raise ProviderError("after_close_priority")
    return until.timestamp()


def _yield_to_close(settings):
    for path in (settings.state / "after_close.lock", settings.reports / "closing_update_v1" / "update.lock"):
        if path.is_file():
            try:
                with exclusive_file_lock(path):
                    pass
            except LockHeldError:
                raise ProviderError("closing_job_active") from None


class WitnessController(RequestController):
    """SDK 真正发起 HTTP 前，在共享账本占位后登记本任务次数，崩溃也不能跳过硬上限。"""

    def __init__(self, settings, plan, records, max_calls):
        policy = load_request_policy(settings)
        until = _admission(datetime.now(BILLING_TIMEZONE))
        super().__init__(
            settings,
            policy=replace(policy, response_cap_bytes=min(CAP, policy.response_cap_bytes)),
            admission_until=until,
        )
        self.plan, self.records, self.max_calls = plan, records, max_calls
        self.calls = 0
        self.key = None
        self.sent_this_run = set()

    def acquire(self, request_bytes, kind, module="other"):
        _yield_to_close(self.settings)
        n = 1 + sum(r["kind"] == kind for r in self.records)
        if kind not in LIMITS or n > LIMITS[kind]:
            raise RequestControlError("request_budget_exhausted")
        if kind == "business":
            prior = sum(r["key"] == self.key and r["kind"] == kind for r in self.records)
            if (
                self.key not in self.plan["requests"]
                or module != "stock_daily"
                or prior >= 2
                or self.calls >= self.max_calls
                or self.key in self.sent_this_run
            ):
                raise RequestControlError("request_budget_exhausted")
        identifier = super().acquire(request_bytes, kind, module)
        try:
            _yield_to_close(self.settings)
            if self.clock() >= self.admission_until:
                raise RequestControlError("history_billing_day_ended")
            entry = dict(
                plan=self.plan["id"],
                kind=kind,
                number=n,
                transfer=identifier,
                key=self.key if kind == "business" else None,
                reserved_at=utc_now(),
            )
            json_new(_folder(self.settings, self.plan) / "attempts" / f"{kind}-{n:03d}.json", entry)
            self.records.append(entry)
        except BaseException:
            self.finish(identifier, 0, "not_dispatched")
            raise
        if kind == "business":
            self.sent_this_run.add(self.key)
            self.calls += 1
        return identifier


def _collect(settings, lake, saved, plan, found, records, keys, max_calls):
    controller = WitnessController(settings, plan, records, max_calls)
    _yield_to_close(settings)
    if not controller.market_request_fits_today("stock_daily"):
        raise ProviderError("client_daily_limit")
    client = ForwardProvider(settings)
    client._control = controller
    with client as provider:
        provider.max_calls = max_calls
        for key in keys:
            params = plan["requests"][key]
            controller.key = key
            if lake.cached(METHOD, params) is not None:
                raise ValueError("请求目录发生变化，重新核对检查点")
            raw = provider.fetch(METHOD, params)
            if key not in controller.sent_this_run:
                raise ValueError("补证响应没有对应的受控传输")
            transfer = next(r["transfer"] for r in reversed(records) if r["key"] == key)
            meta = provider.meta | dict(witness_plan=plan["id"], witness_transfer=transfer)
            record = lake.save_raw(METHOD, params, raw, meta, provider.sensitive_values)
            found[key] = read_window(
                PublicationReader(settings), record, key, params, plan["id"], saved["published_at"]
            )


def fetch_witness(settings, *, write=False, max_calls=1, retry_failed=False):
    if write is not True:
        raise ValueError("取回见证需要显式 --write")
    if type(max_calls) is not int or not 1 <= max_calls <= MAX_BATCHES:
        raise ValueError("本轮业务请求上限须在 1 至 14")
    saved, _, plan = scope(settings)
    local = isolated(settings)
    with Lake(local) as lake, lake.writer():
        folder = _folder(settings, plan)
        path = folder / "plan.json"
        if path.is_file():
            if json.loads(path.read_bytes()) != plan:
                raise ValueError("固定补证计划已变化")
        else:
            json_new(path, plan)
        records = attempts(settings, plan)
        found = cached_windows(settings, plan, saved["published_at"])
        attempts_by_key = Counter(r["key"] for r in records if r["kind"] == "business")
        before = len(records)
        # 有完整 Raw 而尚未入库时不可重发。尤其不能在刚完成网络传输后崩溃时静默重下。
        if len(list(local.raw.glob("pandadata/get_stock_daily_post/year=*/month=*/*/manifest.json"))) != len(
            found
        ):
            raise ValueError("发现未登记或重复的原始回执，需先核对")
        keys = [
            k
            for k in plan["requests"]
            if k not in found
            and (attempts_by_key[k] == 0 or (retry_failed is True and attempts_by_key[k] < 2))
        ]
        remaining = pending_summary(plan, found, records)["requests_remaining"]
        keys = keys[: min(max_calls, remaining["business"])] if remaining["authentication"] else []
        stopped = None
        if not keys and len(found) < len(plan["requests"]):
            stopped = "budget_exhausted_or_explicit_retry_required"
        if keys:
            try:
                _collect(settings, lake, saved, plan, found, records, keys, max_calls)
            except (ProviderError, RequestControlError) as exc:
                stopped = exc.category
                json_new(
                    folder / "failures" / (utc_now().replace(":", "-") + ".json"),
                    dict(at=utc_now(), category=stopped, transfers=records[before:]),
                )
        return pending_summary(plan, found, records) | dict(
            stopped=stopped,
            transfers_this_run=len(records) - before,
            calls_this_run=sum(r["kind"] == "business" for r in records[before:]),
        )
