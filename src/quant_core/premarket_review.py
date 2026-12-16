"""A versioned 09:15 readiness notice. This stage has no order or brokerage interface."""
from collections import Counter
from datetime import datetime
import json
import math
from pathlib import Path

import duckdb

from . import premarket_clock as clock, premarket_state, premarket_study, strategy_registry
from . import premarket_cycle_receipt as cycles
from .experiments import catalog
from .infra.hashing import fingerprint, sha256
from .infra.locking import LockHeldError, exclusive_file_lock
from .infra.publication import PublicationReader, update_pointer, write_object
from .request_control import BILLING_TIMEZONE

KIND = "premarket_review_v1"
MAX_DRAWDOWN = 0.10
ERRORS = (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError, duckdb.Error)
REASONS = {
    "source_error": "交易日历或上次盘后回执未核实",
    "time_expired": "已到或晚于 09:15，不能作为当日盘前预案",
    "close_incomplete": "上次盘后仍有数据域未通过，依赖它的方案须等待",
    "watch_late": "观察榜单未在本次截止前封存",
    "research_unverified": "历史研究登记无法复核",
    "no_accepted_strategy": "还没有通过当时可得性、成本、容量、样本外和回撤检查的实盘策略",
    "market_state_missing": "尚无盘前已核实的停复牌、风险警示、价格限制及公司行动快照",
    "account_unverified": "持仓代码、可卖股数、现金和账户权益高点缺少确认",
    "fees_unverified": "券商双边费用和最低收费缺少确认",
    "source_changed": "检查后源版本已变化，请重新检查",
    "previous_session": "该份结果不属于当前应检查的交易日",
}


def _risk(values):
    drawdowns = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("invalid_observed_drawdown")
        drawdowns.append(abs(value))
    return dict(n=len(drawdowns), minimum=min(drawdowns, default=None),
                exceeds=sum(d > MAX_DRAWDOWN for d in drawdowns))


def research(settings):
    """Keep rows and duplicate controls. Registry flags are not backtest verdicts."""
    reader = PublicationReader(settings)
    entries = catalog.records(settings)
    seen, long, recent, capacity = [], [], [], []
    for item in entries:
        doc = reader.json(item["publication"])
        seen.append(dict(family=item["family"], level=item["level"], publication=item["publication"]))
        if item["family"] == "trend":
            for row in doc["snapshot"]["rows"]:
                long.append(row["dd"])
                recent.append(row["recent_dd"])
        elif item["family"] == "capacity":
            for row in doc["portfolios"]:
                capacity.append({k: row.get(k) for k in (
                    "name", "initial_cash", "max_drawdown", "mean_cash_weight", "net_return",
                    "blocked_orders", "total_orders", "capacity_realism", "start", "end")})
    reader.confirm_unchanged()
    policies = strategy_registry.load_strategies()
    return dict(records=seen, families=dict(Counter(r["family"] for r in seen)),
                only_hash=sum(r["level"] == "hash_only" for r in seen),
                threshold=MAX_DRAWDOWN, long=_risk(long), recent=_risk(recent),
                capacity=capacity, duplicates_retained=True, historical_only=True,
                registry=sha256(strategy_registry.REGISTRY_PATH),
                observation=[rule.id for rule in policies if rule.auto_run],
                research_ready=False)


def _now():
    return datetime.now(BILLING_TIMEZONE)


def _support(settings, timing):
    """Read only materialized observations for this date. Never reuse an earlier target."""
    target = timing["target"]
    state = premarket_state.status(settings, day=target)
    if "manifest" in state:
        reader = PublicationReader(settings)
        body = reader.json(state["manifest"])["body"]
        inputs = reader.json(body["intent"])["inputs"]
        if (state["day"] != target or state["previous"] != timing["previous"]
                or any(inputs["refs"][k] != timing["sources"][k] for k in ("daily", "audit"))
                or ("watch" in inputs["refs"] and inputs["refs"]["watch"] != timing["sources"]["watch"])
                or clock.local(state["checked_at"]) > _now() or state["executable"] is not False):
            raise ValueError("outdated_observation")
    study = premarket_study.status(settings)
    aligned = False
    if study:
        registration = PublicationReader(settings).json(study["registration"])
        aligned = (study["summary"]["through"] == timing["previous"]
                   and study["summary"]["latest"]["target"] == target
                   and all(registration["refs"][k] == timing["sources"][k] for k in ("daily", "audit"))
                   and clock.local(study["finished_at"]) <= _now())
    return dict(state=state, research_record=study if aligned else None)


def _implementation():
    paths = (__file__, clock.__file__, catalog.__file__, strategy_registry.__file__, cycles.__file__)
    return {Path(p).name: sha256(p) for p in paths} | premarket_state._implementation()


def _inspect(settings):
    checks, errors = {}, {}
    for key, function in (("timing", lambda: clock.review(settings, _now())),
                          ("research", lambda: research(settings))):
        try:
            checks[key] = function()
        except ERRORS as exc:
            errors[key] = type(exc).__name__
    if "timing" in checks:
        try:
            checks["support"] = _support(settings, checks["timing"])
        except ERRORS as exc:
            errors["support"] = type(exc).__name__
    return dict(**checks, errors=errors, implementation=_implementation())


def decision(inputs, now):
    """An explicit refusal to issue instructions is distinct from a hold or a zero-weight trade."""
    now = clock.local(now)
    timing = inputs.get("timing")
    target = timing["target"] if timing else None
    blocks = []
    if not timing:
        blocks.append("source_error")
    else:
        if now >= clock.cutoff(target):
            blocks.append("time_expired")
        if not timing["close"]["strict"]:
            blocks.append("close_incomplete")
        if not timing["legacy"]["latest_timely"]:
            blocks.append("watch_late")
    if not inputs.get("research"):
        blocks.append("research_unverified")
    # Phase one observes the archive only. Account evidence, broker confirmation
    # and a prospective admission are intentionally not inferred from it.
    blocks.extend(("no_accepted_strategy", "market_state_missing", "account_unverified", "fees_unverified"))
    return dict(kind=KIND, target=target, deadline=timing["deadline"] if timing else None,
                finished_at=now.isoformat(), on_time=bool(target and now < clock.cutoff(target)),
                status="blocked", reasons=blocks, messages=[REASONS[k] for k in blocks], orders=[],
                plan=dict(targets=None, weights=None, opening_limits=None, fallback=None, exits=None,
                          abandon="没有可执行预案，不生成交易指令"),
                version=fingerprint(inputs), inputs=inputs, research_ready=False, executable=False)


def _current(settings):
    base = settings.reports / KIND
    pointer = base / "current.json"
    if not pointer.is_file():
        return None
    ref = json.loads(pointer.read_bytes())
    doc = PublicationReader(settings).json(ref)
    if (doc["kind"] != KIND or ref["path"] != f"reports/{KIND}/runs/{ref['sha256']}.json"
            or decision(doc["inputs"], doc["finished_at"]) != {k: v for k, v in doc.items() if k != "previous"}):
        raise ValueError("invalid_premarket_notice")
    return doc | dict(receipt=ref)


def summary(value):
    if not value:
        return None
    result = {k: v for k, v in value.items() if k not in {"inputs", "previous"}}
    timing = value["inputs"].get("timing")
    study = value["inputs"].get("research")
    result.update(errors=value["inputs"]["errors"])
    if "requested_day" in value["inputs"]:
        result["requested_day"] = value["inputs"]["requested_day"]
    if support := value["inputs"].get("support"):
        result["market_observation"] = support["state"]
        if record := support["research_record"]:
            tally = record["summary"]
            result["study_audit"] = dict(
                version=record["version"], registration=record["registration"]["sha256"],
                target=tally["latest"]["target"], signals=tally["signals"], candidates=tally["candidates"],
                rows=tally["rows"], timely_check=tally["timely_check"],
                latest_candidates=tally["latest"]["historical_candidates"], executable=False,
            )
    if timing:
        result.update(previous_session=timing["previous"], gates=timing["close"]["gates"],
                      close_release=timing["sources"]["daily"]["sha256"],
                      audit_release=timing["sources"]["audit"]["sha256"],
                      watch_release=(timing["sources"].get("watch") or {}).get("sha256"),
                      observations={k:v for k,v in timing["legacy"].items() if k != "clock"})
    if study:
        result.update(studies={k: study[k] for k in ("families", "only_hash", "long", "recent", "threshold")})
    return result


def status(settings):
    """Recheck dates and pins on display, never run research or fetch a missing input."""
    record = _current(settings)
    if not record:
        return None
    now = _now()
    notes = []
    try:
        timing = record["inputs"]["timing"]
        prev, target, refs = clock.sessions(settings, now)
        if (prev, target) != (timing["previous"], timing["target"]):
            notes.append("previous_session")
        if (record["inputs"].get("implementation") != _implementation()
                or timing["sources"] != clock.report_refs(settings) or refs != timing["calendars"]
                or record["inputs"]["research"]["registry"] != sha256(strategy_registry.REGISTRY_PATH)):
            notes.append("source_changed")
        if "support" in record["inputs"] and _support(settings, timing) != record["inputs"]["support"]:
            if "source_changed" not in notes:
                notes.append("source_changed")
        if record["inputs"]["errors"] or now < clock.local(record["finished_at"]):
            notes.append("source_error")
        if now >= clock.cutoff(timing["target"]):
            notes.append("time_expired")
    except ERRORS:
        notes.append("source_error")
    result = summary(record) | dict(stale=bool(notes), warnings=[REASONS[k] for k in notes])
    try:
        previous = cycles.latest(settings, clock.local(now).date().isoformat(), record["receipt"], now)
        if previous:
            result["last_cycle"] = previous
    except ERRORS:
        result["cycle_unverified"] = True
    return result


def run(settings, *, write=False):
    if type(write) is not bool:
        raise ValueError("premarket_write_flag")
    if not write:
        return summary(decision(_inspect(settings), _now()))
    folder = settings.reports / KIND
    with exclusive_file_lock(folder / "publish.lock"):
        previous = _current(settings)
        inputs = _inspect(settings)
        if inputs.get("timing") and inputs["timing"]["sources"] != clock.report_refs(settings):
            raise ValueError("premarket_sources_changed")
        if "support" in inputs and inputs["support"] != _support(settings, inputs["timing"]):
            raise ValueError("premarket_support_changed")
        checked = _now()
        if not inputs.get("timing"):
            inputs = inputs | dict(requested_day=clock.local(checked).date().isoformat())
        record = decision(inputs, checked)
        if previous and previous["version"] == record["version"] and previous["on_time"] == record["on_time"]:
            return summary(previous)
        record["previous"] = previous["receipt"] if previous else None
        ref = write_object(settings, folder / "runs", record)
        if PublicationReader(settings).json(ref) != record:
            raise ValueError("premarket_review_readback_mismatch")
        if record["on_time"] and _now() >= clock.cutoff(record["target"]):
            raise ValueError("premarket_deadline_crossed")
        update_pointer(folder / "current.json", ref)
        # A slow atomic publication may itself have crossed the deadline.
        published = _now()
        if record["on_time"] and published >= clock.cutoff(record["target"]):
            late = decision(inputs, published) | dict(previous=ref)
            late_ref = write_object(settings, folder / "runs", late)
            if PublicationReader(settings).json(late_ref) != late:
                raise ValueError("premarket_review_readback_mismatch")
            update_pointer(folder / "current.json", late_ref)
        return summary(_current(settings))


def _refusal(settings, day, reason, *, publish=True):
    """Persist a date-scoped refusal even if the calendar or current notice cannot be read."""
    inputs = dict(
        requested_day=day, errors={"timing": reason}, implementation={Path(__file__).name: sha256(__file__)}
    )
    record = decision(inputs, _now())
    folder = settings.reports / KIND
    pointed = False
    try:
        with exclusive_file_lock(folder / "publish.lock"):
            previous = _current(settings) if publish else None
            record["previous"] = previous["receipt"] if previous else None
            ref = write_object(settings, folder / "runs", record)
            if publish:
                update_pointer(folder / "current.json", ref)
                pointed = True
    except (*ERRORS, LockHeldError):
        # Keep the evidence without overwriting an unreadable or concurrently published pointer.
        ref = write_object(settings, folder / "runs", record)
    return summary(record | dict(receipt=ref)) | dict(
        capture_attempted=False, capture_reason=reason, sent=False, current_updated=pointed
    )


def _capture_summary(state, error):
    if state is None:
        known_unsent = error in premarket_state.budget.REFUSALS or error in (
            "LockHeldError",
            "premarket_day_already_claimed",
            "premarket_preflight_changed",
            "outside_today_before_0915",
            "not_today_trading_session",
        )
        return dict(
            capture_attempted=False if known_unsent else None,
            sent=False if known_unsent else None,
            capture_reason=error or "unconfirmed_capture",
            capture=None,
        )
    failed = next((c["state"] for c in state["calls"] if c["state"] != "observed"), None)
    reason = state["stop_reason"] or failed
    if not reason and state["status"] != "early_observation_only":
        reason = state["status"]
    metrics = {
        k: state[k]
        for k in (
            "status",
            "attempted",
            "authentication_transfers",
            "business_transfers",
            "http_transfers",
            "published_at",
            "before_cutoff",
            "fee_amount",
            "fees_verified",
        )
    }
    metrics["manifest"] = state.get("manifest")
    metrics["confirmed_at"] = state.get("confirmed_at")
    return dict(
        capture_attempted=bool(state["attempted"] or state["http_transfers"]),
        sent=bool(state["http_transfers"]),
        capture_reason=reason,
        capture=metrics,
    )


def _failed_refresh(before, outcome, now, reason):
    return (
        before
        | outcome
        | dict(
            refresh_failed=True,
            stale=True,
            on_time=False,
            prior_notice_on_time=before["on_time"],
            before_capture=before["receipt"],
            cycle_finished_at=now.isoformat(),
            refresh_reason=reason,
            capture_reason=outcome["capture_reason"] or reason,
        )
    )


def cycle(settings, *, write=False):
    """One explicit, date-scoped invocation. Persist a refusal before waiting for any remote service."""
    if type(write) is not bool:
        raise ValueError("premarket_write_flag")
    if not write:
        return dict(plan=premarket_state.plan(settings), preview=run(settings), sent=False)
    start = clock.local(_now())
    today = start.date().isoformat()
    if start >= clock.cutoff(today):
        raise ValueError("outside_today_before_0915")
    try:
        with exclusive_file_lock(settings.reports / KIND / "cycle.lock"):
            outcome = _cycle(settings, start, today)
            try:
                return cycles.record(settings, start, outcome, _now)
            except ERRORS:
                return outcome | dict(cycle_unverified=True, on_time=False, stale=True)
    except LockHeldError:
        return _refusal(settings, today, "cycle_busy", publish=False)


def _cycle(settings, start, today):
    try:
        preflight = premarket_state.plan(settings, day=today)
        if clock.sessions(settings, start)[1] != today:
            return dict(status="not_due", orders=[], executable=False, day=today, sent=False)
        before = run(settings, write=True)
    except (*ERRORS, LockHeldError) as exc:
        return _refusal(settings, today, type(exc).__name__)
    receipt = before.get("receipt")
    if before.get("target") not in (None, today):
        return _refusal(settings, today, "target_changed")
    ready_at = _now()
    if ready_at < start or not premarket_state.allowed(ready_at, today):
        return _refusal(settings, today, "invalid_preflight_clock")
    if (
        before.get("target") != today
        or not before["on_time"]
        or before["orders"]
        or before["executable"] is not False
        or not receipt
        or not preflight["permitted"]
        or before["errors"]
    ):
        return before | dict(
            capture_attempted=False, sent=False, capture_reason=preflight.get("reason", "not_ready")
        )
    if (
        not preflight.get("fingerprint")
        or preflight["day"] != today
        or before["close_release"] != preflight["refs"]["daily"]["sha256"]
        or before["audit_release"] != preflight["refs"]["audit"]["sha256"]
        or before.get("watch_release") != (preflight["refs"].get("watch") or {}).get("sha256")
    ):
        return before | dict(capture_attempted=False, sent=False, capture_reason="anchor_changed")
    error = state = None
    try:
        state = premarket_state.run(
            settings, day=today, write=True, expected_fingerprint=preflight["fingerprint"]
        )
    except (*ERRORS, LockHeldError) as exc:
        safe = (
            "premarket_preflight_changed",
            "premarket_day_already_claimed",
            "outside_today_before_0915",
            "not_today_trading_session",
            "premarket_data_readback_mismatch",
        )
        error = str(exc) if str(exc) in safe + premarket_state.budget.REFUSALS else type(exc).__name__
    outcome = _capture_summary(state, error)
    end = _now()
    if end < start or not premarket_state.allowed(end, today):
        return _failed_refresh(before, outcome, end, "invalid_final_clock")
    try:
        after = run(settings, write=True)
    except (*ERRORS, LockHeldError) as exc:
        return _failed_refresh(before, outcome, _now(), type(exc).__name__)
    finished = _now()
    if after.get("target") != today:
        return _failed_refresh(before, outcome, finished, "target_changed")
    if finished < end or not premarket_state.allowed(finished, today):
        return _failed_refresh(before, outcome, finished, "invalid_final_clock")
    if after["errors"]:
        return _failed_refresh(before, outcome, finished, "support_unverified")
    return after | outcome | dict(before_capture=receipt, cycle_finished_at=finished.isoformat())
