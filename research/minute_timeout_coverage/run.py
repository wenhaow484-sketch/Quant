"""Trace the 14 settled minute timeouts to their successful raw receipts and published prices."""

import argparse
from collections import defaultdict
from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
import sys

import duckdb
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from quant_core.bulk_month import fingerprint
from quant_core.config import load_settings
from quant_core.lake import sha256
from quant_core.locking import exclusive_file_lock
from quant_core.market_factor_store import write_object
from quant_core.minute_catalog import partitions
from quant_core.minute_evidence import read_ledger_lock
from quant_core.minute_job import START, END, job_folder
from quant_core.minute_quality import SUSPENDED, read_bars, receipt_files
from quant_core.minute_review import index_review
from quant_core.minute_source import (
    FIELDS,
    KIND,
    METHODS,
    MinuteProvider,
    cached_raw,
    day_reference,
    parameters,
    save_response,
)
from quant_core.published_experiments import PublicationReader


BILLING_DAY = "2026-11-29"
INCIDENT = "5d381be64660bfcbd8bbae7eb3ca56e9369dc24cf78eec9275116215c872e5e7"
EXPECTED_DAYS = {"2026-08-11", "2026-08-10", "2026-07-23"}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def requested(settings, reader):
    with (
        read_ledger_lock(settings.state / "api_control.lock"),
        duckdb.connect(str(settings.state / "api_control.duckdb"), read_only=True) as db,
    ):
        rows = db.execute(
            """select attempt_id,evidence_path,evidence_sha256 from minute_timeout_settlements
            join network_attempts using(attempt_id) join network_modules using(attempt_id)
            where day=? and evidence_sha256=? and finished and category='network_or_timeout' and module='stock_minute'""",
            [BILLING_DAY, INCIDENT],
        ).fetchall()
    files = {(p, h) for _, p, h in rows}
    require(len(files) == 1 and len(rows) == 14, "unexpected_settlement")
    path, digest = files.pop()
    ref = dict(path=path, sha256=digest)
    ledger = reader.json(ref)
    expected = {m["event_line"]: m for m in ledger["matched"]}
    require(
        {m["request_id"] for m in expected.values()} == {i for i, _, _ in rows}, "different_attempt_ids"
    )
    scoped = defaultdict(lambda: defaultdict(list))
    attempts = {}
    folder = job_folder(settings, START, END, 512)
    with (folder / "events.jsonl").open("rb") as events:
        for number, line in enumerate(events, 1):
            if number not in expected:
                continue
            m, event = expected[number], json.loads(line)
            day, method, params = event["day"], event["method"], event["params"]
            rid = m["request_id"]
            require(
                fingerprint(event) == m["event_sha256"]
                and event["transfer_ids"] == [rid]
                and fingerprint([method, params]) == m["request_key"]
                and params == parameters(method, params["symbol"], day),
                "unverified_original_request",
            )
            adj = next(k for k, v in METHODS.items() if v == method)
            attempts[rid] = dict(
                day=day,
                adjustment=adj,
                symbols=len(params["symbol"]),
                ended_at=m["ended_at"],
                request_key=m["request_key"],
                event_line=number,
            )
            for code in params["symbol"]:
                scoped[day, adj][code].append(rid)
            if len(attempts) == len(rows):
                break
    require(len(attempts) == len(rows) and {d for d, _ in scoped} == EXPECTED_DAYS, "scope_incomplete")
    return ref, scoped, attempts


def check_group(db, settings, reader, part, adj, members, attempts):
    day = part["day"]
    manifest = reader.json(part["ref"])
    method = METHODS[adj]
    receipt_for, sources, recovered = {}, [], set()
    for ref in manifest["inputs"]["raw"][adj]:
        item = reader.json(ref)
        selected = set(item["params"]["symbol"]) & members.keys()
        if not selected:
            continue
        transfers = [r for r in item["metrics"]["responses"] if r["kind"] == "business"]
        require(
            item["method"] == method
            and item["params"] == parameters(method, item["params"]["symbol"], day)
            and item["response"]["http_status"] == 200
            and not item["missing_fields"]
            and len(transfers) == 1
            and reader.file(item["wire"]).stat().st_size
            == item["wire_bytes"]
            == transfers[0]["response_body_bytes"],
            "unverified_recovery_receipt",
        )
        success = transfers[0]["request_id"]
        for code in selected:
            require(
                code not in receipt_for
                and success not in attempts
                and all(
                    datetime.fromisoformat(item["observed_at"])
                    > datetime.fromisoformat(attempts[i]["ended_at"])
                    for i in members[code]
                ),
                "ambiguous_or_earlier_recovery",
            )
            receipt_for[code] = (ref, success)
        recovered.add(success)
        sources.append(ref)
    require(receipt_for.keys() == members.keys(), "raw_receipts_do_not_cover_original_scope")
    read_bars(db, receipt_files(settings, sources, method), day)
    db.register("codes", pd.DataFrame({"stock_code": sorted(members)}))
    daily = day_reference(settings, day, manifest["inputs"]["source"])
    db.register("daily_identity", daily[["stock_code", "security_id", "is_suspended"]])
    db.execute(
        """create or replace temp view raw_scope as select b.* from bars b join codes using(stock_code)"""
    )
    covpath = str(reader.file(manifest["files"]["coverage"]))
    corepath = str(reader.file(manifest["files"][adj]))
    core_values = "open,high,low,close,volume_native,amount_native,num_trades".split(",")
    same = " and ".join(f"p.{k} is not distinct from b.{k}" for k in core_values)
    rows = db.execute(
        f"""with r as (
          select stock_code,count(*) n,count(distinct bar_time) times,
                 countif(session_ok and batch_ok and value_ok and cast(bar_time as date)=?) valid,
                 countif(num_trades=0 and volume_native=0 and amount_native=0) quiet
          from raw_scope group by stock_code),
        p as (select * from read_parquet(?) join codes using(stock_code)),
        stored as (select p.stock_code,count(*) n,count(distinct p.bar_time) times,
          countif(b.bar_time is not null and p.trade_date=? and p.adjustment=? and p.frequency='1m'
                  and p.version=? and p.security_id=d.security_id and ({same})) exact
          from p left join raw_scope b using(stock_code,bar_time) join daily_identity d using(stock_code) group by p.stock_code)
        select c.stock_code,q.security_id,q.status,q.is_suspended,d.is_suspended,r.n,r.times,r.valid,r.quiet,
               coalesce(p.n,0),coalesce(p.times,0),coalesce(p.exact,0),q.n,q.n_times
        from codes c join daily_identity d using(stock_code)
        join read_parquet(?) q on q.stock_code=c.stock_code and q.security_id=d.security_id
        left join r on r.stock_code=c.stock_code left join stored p on p.stock_code=c.stock_code
        where q.trade_date=? and q.adjustment=? and q.version=? order by c.stock_code""",
        [day, corepath, day, adj, part["version"], covpath, day, adj, part["version"]],
    ).fetchall()
    require(len(rows) == len(members) == len({r[0] for r in rows}), "coverage_identity_mismatch")
    details = []
    for (
        code,
        sid,
        status,
        suspended,
        daily_suspended,
        n,
        times,
        valid,
        quiet,
        kept,
        keys,
        exact,
        recorded,
        labels,
    ) in rows:
        require(
            n == times == valid == recorded == labels == 240 and suspended == daily_suspended,
            "incomplete_raw_or_conflicting_daily_coverage:" + code,
        )
        if status == "accepted":
            require(
                not suspended and kept == keys == exact == 240, "stored_prices_differ_from_raw:" + code
            )
        elif status in SUSPENDED:
            require(
                suspended and quiet == 240 and kept == 0, "unexpected_activity_during_suspension:" + code
            )
        else:
            require(not suspended and kept == 0, "inconsistent_quarantine:" + code)
        ref, success = receipt_for[code]
        details.append(
            dict(
                day=day,
                adjustment=adj,
                stock_code=code,
                security_id=sid,
                status=status,
                original_attempt_ids=members[code],
                recovered_attempt_id=success,
                recovered_receipt=ref,
                raw_minutes=n,
                distinct_valid_minutes=times,
                quiet_minutes=quiet,
                published_minutes=kept,
                exact_price_and_activity_rows=exact,
            )
        )
    request_ids = sorted({i for v in members.values() for i in v})
    group = dict(
        day=day,
        adjustment=adj,
        requests=len(request_ids),
        request_ids=request_ids,
        recovered_batches=len(recovered),
        stocks=len(details),
        raw_rows=sum(r["raw_minutes"] for r in details),
        accepted=sum(r["status"] == "accepted" for r in details),
        suspended=[r["stock_code"] for r in details if r["status"] in SUSPENDED],
        accepted_rows=sum(r["published_minutes"] for r in details),
        reviews={},
    )
    return group, details


def single_recheck(db, settings, reader, part, detail, write):
    day, adj, code = detail["day"], detail["adjustment"], detail["stock_code"]
    method = METHODS[adj]
    args = parameters(method, [code], day)
    separate = replace(settings, raw=settings.raw / "rechecks" / "timeout-coverage-20261129")
    ref = cached_raw(separate, method, args)
    if not ref and write:
        with MinuteProvider(settings) as provider:
            ref = save_response(separate, provider, method, args)
    require(ref is not None, "missing_independent_receipt")
    fresh = reader.json(ref)
    original = reader.json(detail["recovered_receipt"])
    transfers = [t for t in fresh["metrics"]["responses"] if t["kind"] == "business"]
    require(
        fresh["response"]["http_status"] == 200
        and fresh["rows"] == 240
        and not fresh["missing_fields"]
        and len(transfers) == 1
        and transfers[0]["request_id"] != detail["recovered_attempt_id"]
        and reader.file(fresh["wire"]).stat().st_size
        == fresh["wire_bytes"]
        == transfers[0]["response_body_bytes"]
        and fresh["method"] == method
        and fresh["params"] == args,
        "invalid_single_recheck",
    )
    fields = ",".join('"' + k + '"' for k in FIELDS)
    paths = [str(reader.file(r["data"])) for r in (original, fresh)]
    differences = db.execute(
        f"""with old as (select {fields} from read_parquet(?) where symbol=?),
        fresh as (select {fields} from read_parquet(?))
        select (select count(*) from (from old except all from fresh)) +
               (select count(*) from (from fresh except all from old))""",
        [paths[0], code, paths[1]],
    ).fetchone()[0]
    require(differences == 0, "original_and_independent_bars_differ")
    manifest = reader.json(part["ref"])
    daily = day_reference(settings, day, manifest["inputs"]["source"])
    d = daily.loc[daily.stock_code == code].iloc[0]
    previous = max(x for x in manifest["inputs"]["source"]["calendar"] if x < day)
    (prior,) = partitions(settings, previous, previous)
    prev_daily = day_reference(settings, previous, reader.json(prior["ref"])["inputs"]["source"])
    prior_close = float(
        prev_daily.loc[
            (prev_daily.stock_code == code) & (prev_daily.security_id == d.security_id), "close"
        ].item()
    )
    values = db.execute(
        """with s as (select *,volume>0 and amount>0 and num_trades>0 as traded,
        min(datetime) filter(where volume>0 and amount>0 and num_trades>0) over() first_trade from read_parquet(?))
        select first(open order by datetime), min(first_trade),first(open order by datetime) filter(where traded),
        max(high) filter(where traded),min(low) filter(where traded),last(close order by datetime) filter(where traded),
        sum(volume),sum(amount),sum(num_trades),countif(traded),countif(datetime<first_trade),
        countif(datetime<first_trade and volume=0 and amount=0 and num_trades=0 and open=high and high=low and low=close and close=?),
        countif(not traded and not(volume=0 and amount=0 and num_trades=0)) from s""",
        [paths[1], prior_close],
    ).fetchone()
    first, when, opening, hi, lo, close, vol, amt, trades, active, leading, carried, mixed = values
    require(
        adj == "plain"
        and detail["status"] == "daily_price_difference"
        and leading == carried > 0
        and mixed == 0
        and d.units_verified
        and not d.is_suspended
        and not d.identity_warning
        and abs(first - d.open) > 1e-6
        and max(abs(a - b) for a, b in zip((opening, hi, lo, close), (d.open, d.high, d.low, d.close)))
        < 1e-6
        and abs(vol - d.volume_shares) <= 1e-6
        and abs(amt - d.amount_cny) <= 1,
        "daily_open_difference_unresolved",
    )
    return dict(
        security_id=detail["security_id"],
        quality_status=detail["status"],
        receipt=ref,
        original_receipt=detail["recovered_receipt"],
        recheck_request_id=transfers[0]["request_id"],
        previous_session=prior["ref"],
        rows=240,
        matched_rows=240,
        first_bar_open=first,
        previous_close=prior_close,
        daily_open=float(d.open),
        first_trade_time=when,
        first_trade_open=opening,
        opening_zero_trade_bars=leading,
        active_minutes=active,
        zero_trade_minutes=240 - active,
        shares=vol,
        amount_cny=amt,
        num_trades=int(trades),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write", action="store_true", help="publish verified evidence and single-stock review bars"
    )
    args = parser.parse_args()
    settings = load_settings()
    reader = PublicationReader(settings)
    settled, scoped, attempts = requested(settings, reader)
    parts = {d: partitions(settings, d, d)[0] for d in EXPECTED_DAYS}
    groups, detail = [], []
    for (day, adj), members in sorted(scoped.items()):
        with duckdb.connect(config={"threads": 2, "memory_limit": "650MB"}) as db:
            group, records = check_group(db, settings, reader, parts[day], adj, members, attempts)
            for r in records:
                if r["status"] not in SUSPENDED | {"accepted"}:
                    group["reviews"][r["stock_code"]] = single_recheck(
                        db, settings, reader, parts[day], r, args.write
                    )
            groups.append(group)
            detail.extend(records)
    for i, attempt in attempts.items():
        rows = [r for r in detail if i in r["original_attempt_ids"]]
        require(len(rows) == attempt["symbols"], "original_request_denominator_mismatch")
        attempt.update(
            raw_rows=sum(r["raw_minutes"] for r in rows),
            accepted_rows=sum(r["published_minutes"] for r in rows),
            suspended=sum(r["status"] in SUSPENDED for r in rows),
            reviewed=sum(r["status"] not in SUSPENDED | {"accepted"} for r in rows),
        )
    report = dict(
        settlement=settled,
        attempts=attempts,
        groups=groups,
        partitions={d: p["ref"] for d, p in parts.items()},
        verifier_sha256=sha256(Path(__file__)),
    )
    if args.write:
        folder = settings.reports / KIND / "timeout_coverage" / BILLING_DAY
        with exclusive_file_lock(settings.state / "minute_timeout_audit.lock", timeout=15):
            report["per_security"] = write_object(settings, folder / "per_security", detail)
            ref = write_object(settings, folder, report)
            index_review(settings, ref)
            print("REPORT", reader.file(ref), flush=True)
    for g in groups:
        print(
            g["day"],
            g["adjustment"],
            g["stocks"],
            g["raw_rows"],
            g["accepted_rows"],
            "suspended",
            g["suspended"],
            "review",
            sorted(g["reviews"]),
        )


if __name__ == "__main__":
    main()
