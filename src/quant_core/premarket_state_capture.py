"""每交易日固定三笔业务请求。请求前占用槽位，超时、失败、空回和崩溃均不得自动补发。"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace

from . import premarket_clock as clock, premarket_budget as budget
from .infra.database import memory_database
from .infra.artifacts import file_reference, json_new
from .infra.config import within_root
from .infra.hashing import sha256
from .interface_probe import PandaDataProbeProvider
from .lake import Lake
from .premarket_state_checks import read_receipt
from .provider import ProviderError
from .request_control import RequestController, RequestControlError

KIND = "premarket_state_v1"


def allowed(now, day):
    local = clock.local(now)
    return local.date().isoformat() == day and local < clock.cutoff(day)


class _OneShotControl(RequestController):
    """保留原配额、认证和失败计量，额外拦下重复 HTTP 传输及排队超时。"""

    def __init__(self, settings, day, now):
        super().__init__(
            settings, policy=budget.policy(settings), admission_until=clock.cutoff(day).timestamp()
        )
        self.day, self.now = day, now
        self.armed: str | None = "authentication"
        self.used: set[str] = set()

    def arm(self, method):
        if method in self.used:
            raise ProviderError("premarket_duplicate_transfer")
        self.armed = method

    def acquire(self, request_bytes, kind, module="other"):
        token = self.armed
        if (
            not token
            or module != "other"
            or type(request_bytes) is not int
            or not 0 <= request_bytes <= budget.MAX_REQUEST
            or token in self.used
            or (kind == "authentication") != (token == "authentication")
            or not allowed(self.now(), self.day)
        ):
            raise ProviderError("premarket_transfer_not_permitted")
        self.armed = None
        self.used.add(token)
        identifier = super().acquire(request_bytes, kind, module)
        if not allowed(self.now(), self.day):
            super().finish(identifier, 0, "premarket_deadline")
            raise ProviderError("premarket_deadline")
        return identifier


def provider_for(settings, requests, control):
    provider = PandaDataProbeProvider(settings)
    provider._approved = {request["key"] for request in requests}
    provider.max_calls = 3
    provider._control = control
    return provider


def _category(exc):
    if isinstance(exc, (ProviderError, RequestControlError)):
        return exc.category
    return type(exc).__name__


def _once(reader, provider, control, lake, day, folder, request, now, check):
    method = request["method"]
    settings = reader.settings
    check()
    started = now()
    if not allowed(started, day):
        return dict(method=method, state="cutoff_reached"), None
    marker = folder / (method + ".json")
    json_new(marker, dict(day=day, request=request, started_at=started.isoformat()))
    ref = file_reference(settings, marker)
    call = dict(method=method, started_at=started.isoformat(), marker=ref)
    table = None
    offset = len(provider.transfer_metrics())
    try:
        if not allowed(now(), day) or sha256(marker) != ref["sha256"]:
            raise ProviderError("premarket_gate_changed")
        control.arm(method)
        frame = provider.fetch(method, deepcopy(request["params"]))
        received = now().isoformat()
        call.update(received_at=received, rows=len(frame))
        metadata = provider.meta | dict(scope=KIND, received_at=received, attempt=ref)
        # Only the frozen observation references these Raw files. A monthly cache
        # cannot select this morning's roster via a generic on-disk raw_batches table.
        with memory_database(threads=1) as db:
            Lake._initialize(db)
            with Lake(lake.settings, reader=db) as archive:
                call["record"] = archive.save_raw(
                    method, request["params"], frame, metadata, provider.sensitive_values
                )
        table, call["state"] = read_receipt(reader, call, request, day)
        if table is not None:
            call["shsz_rows"] = len(table)
    except Exception as exc:
        call.update(state="error", category=_category(exc))
    call["finished_at"] = now().isoformat()
    transfers = provider.transfer_metrics()[offset:]
    call["http_calls"] = len(transfers)
    if len(transfers) == 1 and transfers[0]["kind"] == "business":
        call["request_id"] = transfers[0]["request_id"]
    elif "record" in call:
        table = None
        call.update(state="unverified_http_count")
    result = folder / (method + ".result.json")
    json_new(result, call)
    reader.file(ref)
    reader.file(file_reference(settings, result))
    return call, table


def capture(reader, folder, request_plan, now, check):
    settings = reader.settings
    day = request_plan["day"]
    requests = request_plan["requests"]
    scoped = replace(
        settings, catalog=within_root(settings.state, KIND + ".duckdb"), raw=within_root(settings.raw, KIND)
    )
    calls, frames = [], {}
    control = _OneShotControl(scoped, day, now)
    if request_plan["quota_policy"] != budget.spec(control.policy):
        raise ValueError("premarket_quota_policy_changed")
    provider = provider_for(scoped, requests, control)
    reason = None
    try:
        with Lake(scoped) as lake, lake.writer():
            check()
            if not allowed(now(), day):
                raise ProviderError("premarket_deadline")
            with provider:
                for request in requests:
                    call, table = _once(reader, provider, control, lake, day, folder, request, now, check)
                    calls.append(call)
                    if table is not None:
                        frames[request["method"]] = table
                    if call["state"] in (
                        "error",
                        "cutoff_reached",
                        "late_or_unordered",
                        "unverified_http_count",
                    ):
                        reason = call.get("category", call["state"])
                        break
    except Exception as exc:
        reason = _category(exc)
    # 未发送的请求不会被误报为失败或空回，失败后也不重新登录。
    for request in requests[len(calls) :]:
        calls.append(dict(method=request["method"], state="not_attempted"))
    transfers = [
        {k: x[k] for k in ("kind", "request_id", "request_body_bytes", "response_body_bytes")}
        for x in provider.transfer_metrics()
    ]
    return dict(calls=calls, stop_reason=reason, transfers=transfers), frames
