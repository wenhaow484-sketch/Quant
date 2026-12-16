"""Settle legacy minute reservations using terminal, byte-matched receipts from the local job."""

from datetime import date, datetime
import json

import duckdb

from .infra.hashing import fingerprint
from .infra.publication import write_object
from .minute_evidence import read_ledger_lock
from .minute_source import KIND, METHODS
from .request_control import METERED_REQUESTS, RequestController


def _proof(folder, pending):
    matches = {}
    events = folder / "events.jsonl"
    if not pending or not events.is_file():
        return matches
    with events.open("rb") as lines:
        for number, line in enumerate(lines, 1):
            if not line.endswith(b"\n"):  # the worker may still be appending this event
                break
            event = json.loads(line)
            if event.get("phase") != "request_failure" or event.get("category") != "network_or_timeout":
                continue
            ids = event.get("transfer_ids", [])
            if len(ids) != 1 or ids[0] not in pending:
                continue
            identifier = ids[0]
            held = pending[identifier]
            method, params = event["method"], event["params"]
            received = event.get("response_body_bytes")
            trade_day = event["day"]
            key = fingerprint([method, params])
            if (
                method not in METHODS.values()
                or key != event["request_key"]
                or params["start_date"] != params["end_date"]
                or params["start_date"] != trade_day.replace("-", "")
                or len(params["symbol"]) != event["symbols"]
                or held["category"] != event["category"]
                or type(received) is not int
                or received != held["response_bytes"]
                or not 0 <= received <= held["reserved_bytes"]
            ):
                continue
            tracker = folder / "attempts" / (key + ".json")
            if not tracker.is_file():
                continue
            records = [
                record for record in json.loads(tracker.read_bytes()) if record["transfer_ids"] == ids
            ]
            if len(records) != 1:
                continue
            record = records[0]
            if (
                record["category"] != event["category"]
                or record["response_body_bytes"] != received
                or not held["started_at"]
                <= datetime.fromisoformat(record["at"]).timestamp()
                <= datetime.fromisoformat(event["updated_at"]).timestamp()
            ):
                continue
            if identifier in matches:
                raise ValueError("duplicate_terminal_minute_failure_evidence")
            matches[identifier] = dict(
                **held,
                request_id=identifier,
                trade_date=trade_day,
                method=method,
                symbols=event["symbols"],
                attempt=event["attempt"],
                ended_at=record["at"],
                released_bytes=held["reserved_bytes"] - received,
                job=folder.name,
                request_key=key,
                event_line=number,
                event_sha256=fingerprint(event),
                tracker_entry_sha256=fingerprint(record),
            )
    return matches


def settle_minute_timeouts(settings, folder, billing_day, *, write=False):
    if date.fromisoformat(billing_day).isoformat() != billing_day:
        raise ValueError("invalid_billing_date")
    control = RequestController(settings)
    pending = {}
    previous = []
    if control.path.is_file():
        with (
            read_ledger_lock(settings.state / "api_control.lock"),
            duckdb.connect(str(control.path), read_only=True) as db,
        ):
            if db.execute(
                "select count(*) from duckdb_tables() where table_name='network_modules'"
            ).fetchone()[0]:
                rows = db.execute(
                    f"""select attempt_id,started_at,request_bytes,response_bytes,reserved_bytes,category
                    from ({METERED_REQUESTS}) where day=? and module='stock_minute' and kind='business'
                    and not finished order by started_at""",
                    [billing_day],
                ).fetchall()
                pending = {
                    i: dict(
                        started_at=t, request_bytes=q, response_bytes=b, reserved_bytes=h, category=c
                    )
                    for i, t, q, b, h, c in rows
                }
            if db.execute(
                "select count(*) from duckdb_tables() where table_name='minute_timeout_settlements'"
            ).fetchone()[0]:
                previous = [
                    dict(path=p, sha256=h)
                    for p, h in db.execute(
                        """select distinct evidence_path,evidence_sha256
                    from minute_timeout_settlements join network_attempts using(attempt_id) where day=?
                    order by evidence_path""",
                        [billing_day],
                    ).fetchall()
                ]
    matched = _proof(folder, pending)
    result = dict(
        billing_day=billing_day,
        module="stock_minute",
        byte_scope="locally_metered_HTTP_response_body_before_decompression",
        matched=list(matched.values()),
        unresolved=[dict(request_id=i, **v) for i, v in pending.items() if i not in matched],
        measured_bytes=sum(r["response_bytes"] for r in matched.values()),
        releasable_bytes=sum(r["released_bytes"] for r in matched.values()),
    )
    released = 0
    count = 0
    if write and matched:
        # The original pending amounts and event/receipt identities are durable before any ledger mutation.
        ref = write_object(
            settings, settings.reports / KIND / "quota_reconciliation" / billing_day, result
        )
        with control._connection() as db:
            db.execute("begin transaction")
            db.execute(
                """create table if not exists minute_timeout_settlements(
                attempt_id varchar primary key, settled_at timestamptz not null,
                evidence_path varchar not null, evidence_sha256 varchar not null)"""
            )
            for i, proof in matched.items():
                changed = db.execute(
                    """update network_attempts set finished=true
                    where attempt_id=? and day=? and started_at=? and kind='business' and not finished
                    and category='network_or_timeout' and request_bytes=? and response_bytes=? and reserved_bytes=?
                    and exists(select 1 from network_modules where attempt_id=? and module='stock_minute')
                    returning attempt_id""",
                    [
                        i,
                        billing_day,
                        proof["started_at"],
                        proof["request_bytes"],
                        proof["response_bytes"],
                        proof["reserved_bytes"],
                        i,
                    ],
                ).fetchone()
                if changed:
                    db.execute(
                        "insert into minute_timeout_settlements values (?,current_timestamp,?,?)",
                        [i, ref["path"], ref["sha256"]],
                    )
                    count += 1
                    released += proof["released_bytes"]
            db.commit()
        if count and ref not in previous:
            previous.append(ref)
    return dict(**result, settled_now=count, released_bytes=released, settlement_reports=previous)
