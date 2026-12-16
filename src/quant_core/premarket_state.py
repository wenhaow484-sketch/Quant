"""当天一次的沪深盘前名单观察。无论收到多少数据，都不写入交易、策略或盘后登记。"""

from __future__ import annotations

from datetime import date, datetime
import json
from pathlib import Path

import duckdb
import pandas as pd

from . import closing_update, premarket_clock as clock, premarket_budget as budget
from .config import PROJECT_ROOT, within_root
from .infra.artifacts import file_reference, json_new
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.parquet import parquet_new, read_pinned_parquet
from .infra.publication import PublicationReader, write_object
from .premarket_state_capture import KIND, allowed, capture
from .premarket_state_checks import METHODS, compare, previous_roster, requests_for
from .request_control import BILLING_TIMEZONE

LIMITS = [
    "no_near_cutoff_recheck",
    "risk_warning_scope_unverified",
    "no_price_limits",
    "no_corporate_action_confirmation",
    "same_day_identity_unverified",
    "vendor_completeness_unknown",
]


def _now():
    return datetime.now(BILLING_TIMEZONE)


def _folder(settings, day):
    return within_root(settings.reports, KIND + "/" + date.fromisoformat(day).isoformat())


def _implementation():
    files = [
        Path(__file__).with_name(name + ".py")
        for name in (
            "premarket_state",
            "premarket_state_capture",
            "premarket_budget",
            "minute_evidence",
            "premarket_state_checks",
            "premarket_clock",
            "premarket_review",
            "forward_inputs",
            "interface_probe",
            "provider",
            "request_control",
            "lake",
        )
    ]
    files.append(PROJECT_ROOT / "scripts/premarket_state.py")
    files.append(PROJECT_ROOT / "scripts/premarket.py")
    return {p.relative_to(PROJECT_ROOT).as_posix(): sha256(p) for p in files}


def _refs(settings):
    refs = clock.report_refs(settings)
    if not refs["daily"] or not refs["audit"]:
        raise ValueError("premarket_missing_anchors")
    return refs


def _day(value, now):
    return date.fromisoformat(value).isoformat() if value else clock.local(now).date().isoformat()


def _prepare(reader, day, now):
    if not allowed(now, day):
        raise ValueError("outside_today_before_0915")
    previous, target, calendars = clock.sessions(reader.settings, now)
    if target != day or previous >= day:
        raise ValueError("not_today_trading_session")
    for ref in calendars.values():
        reader.calendar(ref)
    refs = _refs(reader.settings)
    if refs.get("watch"):
        reader.file(refs["watch"])
    roster, proof = previous_roster(reader, refs, previous, day, now)
    inputs = dict(
        day=day,
        previous=previous,
        deadline=clock.cutoff(day).isoformat(),
        calendars=calendars,
        refs=refs,
        previous_market=proof,
        requests=requests_for(day),
        quota_policy=budget.spec(budget.policy(reader.settings)),
        implementation=_implementation(),
    )
    return inputs, roster


def _validate(reader, inputs, attempt):
    if _refs(reader.settings) != inputs["refs"] or _implementation() != inputs["implementation"]:
        raise ValueError("premarket_source_changed")
    if reader.json(attempt)["inputs"] != inputs:
        raise ValueError("premarket_intent_changed")
    for ref in list(reader.inputs.values()):
        reader.file(ref, data_root=ref["root"] == "data_root")


def _occupied(folder):
    return folder.is_dir() and any(folder.iterdir())


def plan(settings, *, day=None):
    now = _now()
    day = _day(day, now)
    reader = PublicationReader(settings)
    result = dict(
        kind=KIND,
        day=day,
        now=now.isoformat(),
        deadline=clock.cutoff(day).isoformat(),
        permitted=False,
        business_limit=3,
        observation_only=True,
    )
    if _occupied(_folder(settings, day)):
        return result | dict(reason="day_already_claimed")
    if not allowed(now, day):
        return result | dict(reason="outside_today_before_0915")
    try:
        inputs, roster = _prepare(reader, day, now)
    except (KeyError, ValueError, TypeError, OSError, IndexError, AttributeError, duckdb.Error) as exc:
        return result | dict(reason="calendar_or_previous_close_unverified", error=type(exc).__name__)
    quota = budget.check(settings, day, _now(), inputs["quota_policy"])
    result["quota"] = quota
    if not allowed(_now(), day):
        return result | dict(reason="outside_today_before_0915")
    if not quota["permitted"]:
        return result | dict(reason=quota["reason"])
    return result | dict(
        permitted=True,
        previous=inputs["previous"],
        previous_rows=len(roster),
        refs=inputs["refs"],
        requests=inputs["requests"],
        fingerprint=fingerprint(inputs),
    )


def _materialize(settings, root, frame):
    path = within_root(root, "observations.parquet")
    parquet_new(frame, path)
    stored = read_pinned_parquet(path)
    try:
        pd.testing.assert_frame_equal(frame, stored, check_dtype=False, check_exact=True)
    except AssertionError:
        raise ValueError("premarket_data_readback_mismatch") from None
    return file_reference(settings, path)


def _publication(reader, ref, body):
    """Only a post-readback observation of the release can attest to its availability."""
    if "checked_before_cutoff" not in body:
        # A v1 receipt only measured the check, never the release of its results.
        return dict(
            status=body["status"],
            checked_before_cutoff=body["before_cutoff"],
            before_cutoff=None,
            published_at=None,
            publication=None,
        )
    marker = _folder(reader.settings, body["day"]) / "published.json"
    receipt = file_reference(reader.settings, marker) if marker.is_file() else None
    published = None
    timely = False
    if receipt:
        stamp = reader.json(receipt)
        if stamp["manifest"] != ref:
            raise ValueError("premarket_publication_mismatch")
        published = stamp["published_at"]
        when = clock.local(published)
        timely = (
            body["checked_before_cutoff"] is True
            and allowed(when, body["day"])
            and clock.local(body["checked_at"]) <= when <= clock.local(_now())
        )
    checked = confirmation = None
    if body.get("publication_check") == "readback_v2":
        proof = marker.with_name("confirmation.json")
        if receipt and proof.is_file():
            confirmation = file_reference(reader.settings, proof)
            witness = reader.json(confirmation)
            if witness["publication"] != receipt or witness["manifest"] != ref:
                raise ValueError("premarket_confirmation_mismatch")
            checked = witness["confirmed_at"]
            seen = clock.local(checked)
            timely = (
                timely
                and allowed(seen, body["day"])
                and clock.local(published) <= seen <= clock.local(_now())
            )
        else:
            timely = False
    complete = timely and body["status"] == "pending_publication"
    return dict(
        status="early_observation_only" if complete else "incomplete_observation",
        checked_before_cutoff=body["checked_before_cutoff"],
        before_cutoff=timely,
        published_at=published,
        publication=receipt,
        confirmed_at=checked,
        confirmation=confirmation,
    )


def _report(settings, ref, day):
    reader = PublicationReader(settings)
    item = reader.json(ref)
    body = item["body"]
    if (
        item["version"] != fingerprint(body)
        or body["kind"] != KIND
        or body["day"] != day
        or body["preopen_eligible"] is not False
        or body["executable"] is not False
        or body["research_ready"] is not False
        or body["market_state_verified"] is not False
        or body["limits"] != LIMITS
    ):
        raise ValueError("invalid_premarket_state_evidence")
    inputs = reader.json(body["intent"])["inputs"]
    if (
        inputs["day"] != day
        or inputs["requests"] != requests_for(day)
        or body["inputs_sha256"] != fingerprint(inputs)
        or [c["method"] for c in body["capture"]["calls"]] != list(METHODS)
    ):
        raise ValueError("invalid_state_request_plan")
    transfers = body["capture"]["transfers"]
    business = [t["request_id"] for t in transfers if t["kind"] == "business"]
    auth = [t["request_id"] for t in transfers if t["kind"] == "authentication"]
    reported = [c["request_id"] for c in body["capture"]["calls"] if "request_id" in c]
    if (
        business != reported
        or len(business) > 3
        or len(auth) > 1
        or len(transfers) != len(auth) + len(business)
        or (auth and transfers[0]["kind"] != "authentication")
        or len({t["request_id"] for t in transfers}) != len(transfers)
    ):
        raise ValueError("premarket_transfer_mismatch")
    for evidence in body["files"]:
        reader.file(evidence, data_root=evidence["root"] == "data_root")
    reader.file(body["data"])
    compact = [
        {k: v for k, v in entry.items() if k not in ("marker", "record")}
        for entry in body["capture"]["calls"]
    ]
    return dict(
        kind=KIND,
        day=day,
        previous=inputs["previous"],
        **_publication(reader, ref, body),
        version=item["version"],
        manifest=ref,
        deadline=inputs["deadline"],
        checked_at=body["checked_at"],
        limits=body["limits"],
        counts=body["counts"],
        calls=compact,
        stop_reason=body["capture"]["stop_reason"],
        attempted=sum("marker" in c for c in body["capture"]["calls"]),
        business_transfers=len(business),
        authentication_transfers=len(auth),
        http_transfers=len(transfers),
        fee_amount=None,
        fees_verified=False,
        research_ready=False,
        market_state_verified=False,
        preopen_eligible=False,
        executable=False,
    )


def status(settings, *, day=None):
    day = _day(day, _now())
    folder = _folder(settings, day)
    pointer = folder / "release.json"
    if pointer.is_file():
        return _report(settings, json.loads(pointer.read_bytes()), day)
    claimed = _occupied(folder)
    return dict(
        kind=KIND,
        day=day,
        status="claimed_or_interrupted" if claimed else "not_attempted",
        attempted=sum((folder / (name + ".json")).is_file() for name in METHODS),
        authentication_transfers=None if claimed else 0,
        business_transfers=None if claimed else 0,
        http_transfers=None if claimed else 0,
        fee_amount=None,
        fees_verified=False,
        executable=False,
        preopen_eligible=False,
    )


def run(settings, *, day=None, write=False, expected_fingerprint=None):
    if type(write) is not bool:
        raise ValueError("premarket_write_flag")
    if not write:
        return plan(settings, day=day)
    day = _day(day, _now())
    folder = _folder(settings, day)
    if not allowed(_now(), day):
        raise ValueError("outside_today_before_0915")
    if _occupied(folder):
        if expected_fingerprint is not None:
            raise ValueError("premarket_day_already_claimed")
        return status(settings, day=day)
    with (
        exclusive_file_lock(settings.state / "after_close.lock", timeout=1.0),
        exclusive_file_lock(settings.reports / closing_update.KIND / "update.lock", timeout=1.0),
        exclusive_file_lock(settings.state / (KIND + ".lock")),
    ):
        if _occupied(folder):
            if expected_fingerprint is not None:
                raise ValueError("premarket_day_already_claimed")
            return status(settings, day=day)
        reader = PublicationReader(settings)
        inputs, roster = _prepare(reader, day, _now())
        if expected_fingerprint is not None and fingerprint(inputs) != expected_fingerprint:
            raise ValueError("premarket_preflight_changed")
        with exclusive_file_lock(settings.state / "api_control.lock", timeout=3.0):
            quota = budget.check(settings, day, _now(), inputs["quota_policy"], locked=True)
            if not quota["permitted"]:
                raise ValueError(quota["reason"])
            started = _now()
            if not allowed(started, day):
                raise ValueError("outside_today_before_0915")
            intent = folder / "intent.json"
            json_new(intent, dict(started_at=started.isoformat(), inputs=inputs, quota=quota))
        attempt = file_reference(settings, intent)

        def check():
            _validate(reader, inputs, attempt)

        calls, frames = capture(reader, folder, inputs, _now, check)
        result, counts = compare(roster, frames, day)
        data = _materialize(settings, folder, result)
        check()
        checked = _now()
        events = [started]
        for call in calls["calls"]:
            events.extend(
                clock.local(call[key]) for key in ("started_at", "received_at", "finished_at") if key in call
            )
        events.append(checked)
        timely = allowed(checked, day) and events == sorted(events)
        complete = (
            not calls["stop_reason"]
            and len(frames) == 3
            and not counts["missing_or_conflicting"]
            and not counts["roster_extras"]
            and not counts["overlaps"]
        )
        state = "pending_publication" if timely and complete else "incomplete_observation"
        body = dict(
            kind=KIND,
            day=day,
            status=state,
            preopen_eligible=False,
            executable=False,
            research_ready=False,
            market_state_verified=False,
            limits=LIMITS,
            intent=attempt,
            inputs_sha256=fingerprint(inputs),
            data=data,
            counts=counts,
            capture=calls,
            checked_at=checked.isoformat(),
            checked_before_cutoff=timely,
            publication_check="readback_v2",
            files=sorted(reader.inputs.values(), key=lambda x: (x["root"], x["path"])),
        )
        ref = write_object(settings, folder / "releases", dict(body=body, version=fingerprint(body)))
        _report(settings, ref, day)
        check()
        json_new(folder / "release.json", ref)
        if json.loads((folder / "release.json").read_bytes()) != ref:
            raise ValueError("premarket_publication_readback_mismatch")
        marker = folder / "published.json"
        stamp = dict(manifest=ref, published_at=_now().isoformat())
        json_new(marker, stamp)
        proof = file_reference(settings, marker)
        if reader.json(proof) != stamp or json.loads((folder / "release.json").read_bytes()) != ref:
            raise ValueError("premarket_publication_readback_mismatch")
        json_new(
            folder / "confirmation.json",
            dict(manifest=ref, publication=proof, confirmed_at=_now().isoformat()),
        )
        return status(settings, day=day)
