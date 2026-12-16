"""Fixed twenty-case notice metadata pilot. A failed or interrupted business request is never repeated."""

import re
from collections import Counter
from datetime import datetime
from pathlib import Path

from . import notice_evidence_scope as scope
from . import notice_evidence_transport as transport
from . import ths_history, ths_index_store
from .ifind_auction_job import ServiceError
from .infra.artifacts import file_reference, json_new, utc_now
from .infra.hashing import fingerprint, sha256
from .infra.locking import LockHeldError, exclusive_file_lock
from .infra.publication import PublicationReader, write_object
from .notice_evidence_response import metadata_only, parse
from .notice_evidence_scope import CAP, ENDPOINT, KIND, STAGES, require

LIMITATIONS = dict(sample_only=True, pit_verified=False, absence_proven=False, research_ready=False)
FINISHED = ("observed", "no_data")


def _base(settings):
    return settings.reports / KIND


def _folder(settings, i):
    return _base(settings) / "requests" / f"{i:02d}"


def _timestamp(value):
    stamp = datetime.fromisoformat(value)
    require(stamp.utcoffset() is not None, "missing_timezone")
    return stamp


def _parsed(payload, i):
    try:
        return parse(payload, i)
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return dict(status="unparsed", rows=[], code=None)


def _entry(settings, reader, scope_id, i):
    folder = _folder(settings, i)
    attempt, final = folder / "attempt.json", folder / "result.json"
    if not attempt.exists():
        require(not folder.exists(), "orphan_request")
        return None
    marker = file_reference(settings, attempt)
    data = reader.json(marker)
    require(
        data["scope_id"] == scope_id
        and data["index"] == i
        and data["query"] == scope.query(i)
        and data["endpoint"] == ENDPOINT,
        "changed_attempt",
    )
    quota = data["quota"]
    require(
        quota
        == transport.quota(dict(errorcode=0, tables=dict(noticeData=quota)), quota["local_prior_attempts"],
                           replay_legacy=quota["unit"] == "calls"),
        "quota_ledger",
    )
    require(_timestamp(data["quota_at"]) <= _timestamp(data["started_at"]), "attempt_time")
    row = dict(index=i, attempt=marker, query=data["query"], started_at=data["started_at"], quota=quota)
    if not final.exists():
        return row | dict(status="uncertain", rows=[])
    ref = file_reference(settings, final)
    result = reader.json(ref)
    require(
        result["attempt"] == marker and _timestamp(result["observed_at"]) >= _timestamp(data["started_at"]),
        "changed_result",
    )
    row.update(result=ref, observed_at=result["observed_at"])
    if "raw" not in result:
        require(result["status"] in ("transport_error", "forbidden_response"), "missing_raw")
        return row | dict(status=result["status"], rows=[], failure=result["failure"])
    raw = result["raw"]
    require(reader.file(raw) == settings.raw / KIND / (raw["sha256"] + ".json"), "raw_path")
    document = reader.json(raw)
    require(
        document["attempt"] == marker
        and document["endpoint"] == ENDPOINT
        and document["query"] == data["query"]
        and document["observed_at"] == result["observed_at"]
        and metadata_only(document["result"]),
        "raw_binding",
    )
    parsed = _parsed(document["result"], i)
    require(
        parsed["status"] == result["status"] and fingerprint(parsed) == result["parsed_sha256"],
        "changed_parsed_result",
    )
    return row | dict(raw=raw, data_volume=document["result"].get("dataVol")) | parsed


def _inventory(settings, scope_id):
    reader = PublicationReader(settings)
    root = _base(settings) / "requests"
    if root.exists():
        require(
            all(d.name in {f"{i:02d}" for i in range(CAP)} and d.is_dir() for d in root.iterdir()),
            "unregistered_request",
        )
    rows = [e for i in range(CAP) if (e := _entry(settings, reader, scope_id, i)) is not None]
    require([r["quota"]["local_prior_attempts"] for r in rows] == list(range(len(rows))), "attempt_sequence")
    require([r["index"] for r in rows] == list(range(len(rows))), "request_order")
    # A lost request directory must not make a previously recorded business call eligible again.
    for path in (_base(settings) / "runs").glob("*.json"):
        if path.name.startswith(".partial-"):
            continue
        require(re.fullmatch("[a-f0-9]{64}", path.stem), "unknown_run")
        receipt = reader.json(dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=path.stem))
        prior = receipt["entries"]
        require(receipt["scope_id"] == scope_id and rows[: len(prior)] == prior, "historical_ledger")
    reader.confirm_unchanged()
    return rows


def _limits(stage, max_calls):
    require(stage in STAGES, "stage")
    limit = len(scope.FINANCE) if stage == "csmar" else len(scope.EVENTS)
    calls = 3 if max_calls is None else max_calls
    require(type(calls) is int and 1 <= calls <= limit, "max_calls")
    return calls


def _summary(entries):
    return dict(
        attempts=len(entries),
        unattempted=CAP - len(entries),
        statuses=dict(Counter(e["status"] for e in entries)),
        metadata_rows=sum(len(e["rows"]) for e in entries),
    )


def metering(entries):
    """Reconcile physical attempts against dataVol and observed usage. Never infer a missing bill."""
    amounts = [e.get("data_volume") for e in entries]
    bills = [v for v in amounts if type(v) is int and v >= 0]
    comparable = [(a, b) for a, b in zip(entries, entries[1:])
                  if type(a.get("data_volume")) is int and a["data_volume"] >= 0]
    return dict(attempts=len(entries), billed_notices=sum(bills), unknown=len(entries) - len(bills),
                prior_call_estimates=sum(e["quota"]["unit"] == "calls" for e in entries),
                bills_equal_row_counts=sum(type(v) is int and v == len(e["rows"])
                                           for v, e in zip(amounts, entries, strict=True)),
                comparable_checks=len(comparable),
                consistent_checks=sum(b["quota"]["usage"] - a["quota"]["usage"] == a["data_volume"]
                                      for a, b in comparable))


def _overrun(entry):
    if entry["status"] != "observed":
        return False
    charged = entry.get("data_volume")
    return (type(charged) is not int or charged != len(entry["rows"])
            or charged > transport.NOTICE_ALLOWANCE)


def _pending(entries, stage):
    if any(_overrun(e) for e in entries):
        return [], "notice_volume_uncertain"
    finished = {r["index"] for r in entries if r["status"] in FINISHED}
    done = {r["index"] for r in entries}
    if stage == "st" and not set(range(len(scope.FINANCE))) <= finished:
        return [], "csmar_first"
    candidates = range(len(scope.FINANCE)) if stage == "csmar" else range(len(scope.FINANCE), CAP)
    return [i for i in candidates if i not in done], None


def plan(settings, *, stage="csmar", max_calls=None):
    calls = _limits(stage, max_calls)
    data = scope.load(settings)
    scope_id = fingerprint(data)
    entries = _inventory(settings, scope_id)
    pending, blocked = _pending(entries, stage)
    return dict(
        status="plan",
        scope_id=scope_id,
        stage=stage,
        cases=data["cases"],
        endpoint=ENDPOINT,
        next_indices=pending[:calls],
        max_calls=calls,
        global_business_cap=CAP,
        notice_reserve_per_call=transport.NOTICE_ALLOWANCE,
        metering=metering(entries),
        max_http=4 * calls,
        blocked_by=blocked,
        summary=_summary(entries),
        **LIMITATIONS,
    )


def _single(settings, client, window, scope_id, index, previous):
    folder = _folder(settings, index)
    require(previous < CAP and not folder.exists(), "already_reserved")
    with exclusive_file_lock(settings.state / ths_index_store.KIND / "ifind_request.lock"):
        window.check()
        allowance = transport.quota(client.preflight(), previous)
        checked = utc_now()
        window.check()
        query = scope.query(index)
        marker = folder / "attempt.json"
        json_new(
            marker,
            dict(
                index=index,
                scope_id=scope_id,
                endpoint=ENDPOINT,
                query=query,
                quota=allowance,
                quota_at=checked,
                started_at=utc_now(),
            ),
        )
        ref = file_reference(settings, marker)
        try:
            reply = client.once(index)
        except ServiceError as exc:
            result = dict(status="transport_error", observed_at=utc_now(), failure=exc.category)
        else:
            at = utc_now()
            if not metadata_only(reply):
                result = dict(
                    status="forbidden_response",
                    observed_at=at,
                    failure="unexpected_non_metadata",
                    rejected_response_sha256=fingerprint(reply),
                )
            else:
                raw = write_object(
                    settings,
                    settings.raw / KIND,
                    dict(attempt=ref, observed_at=at, endpoint=ENDPOINT, query=query, result=reply),
                )
                parsed = _parsed(reply, index)
                result = dict(
                    status=parsed["status"], observed_at=at, raw=raw, parsed_sha256=fingerprint(parsed)
                )
        json_new(folder / "result.json", dict(attempt=ref, **result))
        if result["status"] == "observed" and _overrun(parsed | dict(data_volume=reply.get("dataVol"))):
            return "notice_volume_uncertain"
    return result["status"]


def _collect(settings, scope_id, indices, previous, window):
    client = transport.OneShot(window)
    try:
        for i in indices:
            try:
                state = _single(settings, client, window, scope_id, i, previous)
            except ServiceError as exc:
                return exc.category
            except LockHeldError:
                return "ifind_busy"
            except (KeyError, ValueError, TypeError, OverflowError):
                return "invalid_quota_or_receipt"
            previous += 1
            if state not in FINISHED:
                return state
    finally:
        client.close()
    return None


def run(settings, *, write=False, stage="csmar", max_calls=None):
    require(write is True, "explicit_write_required")
    calls = _limits(stage, max_calls)
    data = scope.load(settings)
    scope_id = fingerprint(data)
    with exclusive_file_lock(settings.state / KIND / "run.lock"):
        entries = _inventory(settings, scope_id)
        pending, blocked = _pending(entries, stage)
        if not pending:
            return dict(
                status="blocked" if blocked else "no_new_requests",
                blocked_by=blocked,
                entries=entries,
                calls=0,
                http=0,
                summary=_summary(entries),
                **LIMITATIONS,
            )
        gate = ths_history.admission(settings, transport.now())
        if not gate["ready"]:
            return dict(
                status="blocked",
                blocked_by="closing_pending",
                pending=gate["pending"],
                calls=0,
                http=0,
                **LIMITATIONS,
            )
        window = transport.Window(calls)
        selected = pending[:calls]
        blocked = _collect(settings, scope_id, selected, len(entries), window)
        rows = _inventory(settings, scope_id)
        result = dict(
            kind=KIND,
            scope_id=scope_id,
            scope=data,
            stage=stage,
            selected=selected,
            status="blocked" if blocked else "checkpoint",
            blocked_by=blocked,
            started_at=window.started.isoformat(),
            finished_at=utc_now(),
            close_day=gate["day"],
            calls=window.calls,
            http=window.http,
            max_calls=calls,
            max_http=4 * calls,
            entries=rows,
            summary=_summary(rows),
            rules={p.name: sha256(p) for p in Path(__file__).parent.glob("notice_evidence*.py")},
            **LIMITATIONS,
        )
        ref = write_object(settings, _base(settings) / "runs", result)
        require(PublicationReader(settings).json(ref) == result, "run_readback")
        return {k: v for k, v in result.items() if k != "scope"} | dict(receipt=ref)


def verify(settings, receipt_sha256=None):
    data = scope.load(settings)
    scope_id = fingerprint(data)
    entries = _inventory(settings, scope_id)
    if receipt_sha256 is not None:
        require(re.fullmatch("[a-f0-9]{64}", receipt_sha256), "receipt_digest")
        path = _base(settings) / "runs" / (receipt_sha256 + ".json")
        ref = dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=receipt_sha256)
        report = PublicationReader(settings).json(ref)
        entries = entries[: len(report["entries"])]
        calls = _limits(report["stage"], report["max_calls"])
        require(
            report["kind"] == KIND
            and report["scope"] == data
            and report["scope_id"] == scope_id
            and report["entries"] == entries
            and report["summary"] == _summary(entries)
            and all(report.get(k) is v for k, v in LIMITATIONS.items())
            and 0 <= report["calls"] <= calls
            and report["calls"] <= report["http"] <= 4 * calls
            and _timestamp(report["started_at"]) <= _timestamp(report["finished_at"]),
            "receipt_replay",
        )
    return dict(
        status="verified",
        receipt_sha256=receipt_sha256,
        metering=metering(entries),
        scope_id=scope_id,
        entries=entries,
        summary=_summary(entries),
        **LIMITATIONS,
    )
