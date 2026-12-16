"""Preserve cycle outcomes independently of a reusable refusal notice. No trading or provider access."""

from datetime import date
import json

from . import premarket_clock as clock
from .config import within_root
from .infra.publication import PublicationReader, update_pointer, write_object

KIND = "premarket_cycle_v1"
REASONS = frozenset(
    {
        "premarket_account_hold",
        "premarket_module_hold",
        "premarket_rate_hold",
        "premarket_cooldown",
        "premarket_quota_unavailable",
        "premarket_quota_policy_changed",
        "premarket_preflight_changed",
        "premarket_day_already_claimed",
        "not_today_trading_session",
        "outside_today_before_0915",
        "premarket_data_readback_mismatch",
        "calendar_or_previous_close_unverified",
        "day_already_claimed",
        "anchor_changed",
        "target_changed",
        "invalid_preflight_clock",
        "invalid_final_clock",
        "not_ready",
        "support_unverified",
        "unconfirmed_capture",
        "capture_unverified",
        "preflight_error",
        "LockHeldError",
        "ValueError",
        "KeyError",
        "OSError",
        "TypeError",
        "IndexError",
        "AttributeError",
        "IOException",
        "authentication",
        "network_or_timeout",
        "empty",
        "invalid_boolean",
        "malformed",
        "cutoff_reached",
        "late_or_unordered",
        "unverified_http_count",
        "incomplete_observation",
        "claimed_or_interrupted",
        "premarket_deadline",
        "premarket_gate_changed",
        "premarket_duplicate_transfer",
        "supplier_daily_limit",
        "client_daily_limit",
        "client_rate_limit",
        "client_cooldown",
        "rate_limit",
        "response_size_limit",
    }
)


def _folder(settings, day):
    return within_root(settings.reports, KIND + "/" + date.fromisoformat(day).isoformat())


def _safe(reason):
    return reason if reason is None or reason in REASONS else "capture_unverified"


def record(settings, start, outcome, now):
    if outcome.get("status") == "not_due":
        return outcome
    day = start.date().isoformat()
    folder = _folder(settings, day)
    capture = outcome.get("capture") or {}
    doc = dict(
        kind=KIND,
        day=day,
        started_at=start.isoformat(),
        finished_at=now().isoformat(),
        notice=outcome.get("receipt"),
        state_manifest=capture.get("manifest"),
        capture_reason=_safe(outcome.get("capture_reason")),
        sent=outcome.get("sent"),
        business_transfers=capture.get("business_transfers"),
        http_transfers=capture.get("http_transfers"),
        refresh_failed=bool(outcome.get("refresh_failed")),
        refresh_reason=_safe(outcome.get("refresh_reason")),
        executable=False,
        research_ready=False,
    )
    ref = write_object(settings, folder / "runs", doc)
    if PublicationReader(settings).json(ref) != doc:
        raise ValueError("invalid_cycle_readback")
    update_pointer(folder / "current.json", ref)
    if json.loads((folder / "current.json").read_bytes()) != ref:
        raise ValueError("invalid_cycle_pointer")
    read_at = clock.local(now())
    if read_at < start or read_at >= clock.cutoff(day):
        outcome = outcome | dict(on_time=False, stale=True)
    return outcome | dict(cycle_receipt=ref, cycle_read_at=read_at.isoformat())


def latest(settings, day, notice, now):
    folder = _folder(settings, day)
    pointer = folder / "current.json"
    if not pointer.is_file():
        return None
    ref = json.loads(pointer.read_bytes())
    reader = PublicationReader(settings)
    obj = reader.json(ref)
    if (
        reader.file(ref) != folder / "runs" / (ref["sha256"] + ".json")
        or obj["kind"] != KIND
        or obj["day"] != day
        or obj["executable"] is not False
        or obj["research_ready"] is not False
        or obj["capture_reason"] != _safe(obj["capture_reason"])
        or obj["refresh_reason"] != _safe(obj["refresh_reason"])
        or type(obj["sent"]) not in (bool, type(None))
    ):
        raise ValueError("invalid_cycle_evidence")
    start, finish = clock.local(obj["started_at"]), clock.local(obj["finished_at"])
    if obj["notice"]:
        reader.file(obj["notice"])
    if obj["state_manifest"]:
        reader.file(obj["state_manifest"])
    reader.confirm_unchanged()
    clock_ok = (
        start.date().isoformat() == day and start <= finish <= clock.local(now) and finish < clock.cutoff(day)
    )
    return obj | dict(receipt=ref, notice_matches=obj["notice"] == notice, finished_before_cutoff=clock_ok)
