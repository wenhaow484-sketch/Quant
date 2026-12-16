"""A detached historical view of the additional ordinary minutes. Never admitted as trade fills."""

from collections import Counter
from contextlib import nullcontext
from pathlib import Path
import re

import pandas as pd

from . import minute_history_evidence as support, minute_matched as base, minute_amount_bounds as bounds
from .config import within_root
from .infra.artifacts import utc_now
from .infra.database import memory_database
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader

replay, tables = base.replay, base.tables
CONTRACT = "minute-history-supplement-v1"
FOLDER = support.extremes.history.FOLDER + "/ordinary_v1"
SUPPORT = "ef508a54210fde4b249b4609759352e8c7ac8a869d62a6c09d893c30e9ea181d"
FLAGS = dict(
    **support.FLAGS,
    adjustment="plain",
    timezone="Asia/Shanghai",
    volume_unit="shares",
    amount_unit="CNY",
    amount_rule="original_no_redistribution",
    price_rule="display_original__ohlc_null_before_first_trade__traded_null_without_activity",
    count_rule="panda_counts_independently_compared_at_daily_level_only",
)


def _require(valid, reason):
    if not valid:
        raise ValueError("history_supplement_" + reason)


def _rules():
    return base._rules() | {Path(p).name: sha256(p) for p in (__file__, support.__file__, bounds.__file__)}


def _inputs():
    return dict(
        contract=CONTRACT,
        support=support._ref(SUPPORT),
        comparison=support.INTRADAY,
        resolution=support.RESOLUTION,
        rules=_rules(),
    )


def _sources(settings):
    anchor = support.run(settings, receipt=SUPPORT)
    reader = PublicationReader(settings)
    reader.file(anchor["receipt"])
    report = reader.json(support.INTRADAY)
    data = replay.store.load(settings, report["source_version"], support.RESOLUTION["sha256"])
    _require(
        report["source"] == data["manifest"] == support.RESOLUTION
        and not data["prior"]
        and report["rules"] == replay.run._rules()
        and not report["blocked_by"]
        and not report["actual"]["unknown_billing_calls"]
        and not report["actual"]["upper_bound_exceeded"]
        and report["summary"]["new"]["securities"] == len(data["active"]) == anchor["conflicts"]
        and len(data["tasks"]) == len(report["links"])
        and replay.stamp(report["finished_at"]) <= replay.stamp(utc_now()),
        "scope",
    )
    return anchor, reader, report, data


def _create_views(db, version):
    db.execute("create temp table binding as select ? as version", [version])
    db.execute("create temp view coverage as select * from records cross join binding")
    db.execute("create temp view differences as select * from delta_rows cross join binding")
    cols = ",".join(
        f'b.{k} as display_{k},case when b.datetime>=c.first_traded_at then b.{k} end as "{k}",'
        f"case when b.volume>0 then b.{k} end as traded_{k}"
        for k in tables.PRICE
    )
    db.execute(f"""create temp view observed as select
        c.trade_date,c.stock_code,c.security_id,b.datetime as bar_time,'1m' as frequency,'plain' as adjustment,
        c.version,{cols},b.volume as volume_shares,b.amount as amount_cny,b.num_trades,
        b.volume>0 as has_trade,b.datetime<c.first_traded_at as leading_empty,
        'PandaData' as quote_source,'PandaData' as num_trades_source,
        c.amount_basis,c.panda_receipt_sha256,c.ifind_receipt_sha256,c.panda_observed_at,c.ifind_observed_at,
        c.research_ready,c.replaces_minutes,true as historical_only,false as executable
        from originals b join coverage c on b.symbol=c.stock_code and b.datetime::date=c.trade_date where c.matched""")
    # Same integer-fen check as the 673-day ledger, in a fresh in-memory database.
    source = "from read_parquet(?,hive_partitioning=false)"
    _require(bounds.TABLE.count(source) == 1, "bounds_query")
    db.execute(bounds.TABLE.replace(source, "from observed"), [version, None, None])
    db.execute("""create temp view plain as select o.*,
        case when has_trade then c.delta end as amount_gap_fen
        from observed o join checks c using(trade_date,stock_code,security_id,bar_time,version)""")
    _require(
        db.execute("select count(*) from checks where not valid or unverified or delta is null").fetchone()
        == (0,),
        "units",
    )


def _stats(db, expected, records, expected_differences):
    legal = " and ".join(
        f'((leading_empty and "{k}" is null) or (not leading_empty and "{k}" is not distinct from display_{k}))'
        f" and ((not has_trade and traded_{k} is null) or (has_trade and traded_{k} is not distinct from display_{k}))"
        for k in tables.PRICE
    )
    result = db.execute(f"""select count(*) as total,countif(has_trade) as active,countif(leading_empty) as leading,
        count(distinct (trade_date,security_id,bar_time)) as unique_minutes,
        count(distinct trade_date) as days,count(distinct security_id) as securities,
        countif(amount_gap_fen<>0) as outside,countif(abs(amount_gap_fen)>100) as over_yuan,
        countif(abs(amount_gap_fen)>=volume_shares and has_trade) as one_fen,
        countif(abs(amount_gap_fen)>=100000000) as million,
        count(distinct (trade_date,security_id)) filter(where abs(amount_gap_fen)>100) as sessions_over_yuan,
        countif(({legal} and has_trade=(amount_gap_fen is not null) and
                (has_trade or (num_trades=0 and amount_cny=0 and volume_shares=0)) and
                not research_ready and not executable and not replaces_minutes) is not true) as invalid
        from plain""")
    stats = dict(zip([c[0] for c in result.description], result.fetchone(), strict=True))
    _require(
        not stats["invalid"]
        and stats["unique_minutes"] == stats["total"] == 240 * expected["matched"]
        and stats["active"] == sum(r["active_minutes"] for r in records if r["matched"])
        and stats["leading"] == sum(r["leading_empty_minutes"] for r in records if r["matched"]),
        "minutes",
    )
    _require(
        db.execute("""select count(*),count(distinct (trade_date,security_id,bar_time)),
                  countif(research_ready is not false) from differences""").fetchone()
        == (expected_differences, expected_differences, 0),
        "differences",
    )
    _require(
        db.execute("""select count(*) from (
         select trade_date,security_id,count(*) n,sum(volume_shares) shares,sum(num_trades) trades,
         sum(round(amount_cny*100)::bigint) cents from plain group by trade_date,security_id
         ) p full join coverage c using(trade_date,security_id)
         where ((c.matched and p.n=240 and p.shares=c.raw_shares and p.trades=c.raw_num_trades and
                 p.cents=round(c.raw_amount_cny*100)::bigint) or
                (not c.matched and p.n is null)) is not true""").fetchone()
        == (0,),
        "daily_sums",
    )
    return stats | dict(
        later_empty=stats["total"] - stats["active"] - stats["leading"],
        decisions=expected,
        different_minutes=expected_differences,
    )


def _stage(db, rows, version, anchor, expected_differences):
    records, frames, deltas = [], [], []
    for item, row, refs, frame in rows:
        decision = tables._coverage(item, row, refs, frame)
        records.append(decision)
        deltas.extend(tables._differences(decision, row))
        if frame is not None:
            frames.append(frame[["symbol", "datetime", *tables.PRICE, "volume", "amount", "num_trades"]])
    expected = {
        k: anchor[v]
        for k, v in (("matched", "matched"), ("disputed", "disputed"), ("close_quarantined", "close"))
        if anchor[v]
    }
    _require(
        len(records)
        == len({(r["trade_date"], r["stock_code"]) for r in records})
        == len({(r["trade_date"], r["security_id"]) for r in records})
        == anchor["conflicts"]
        and dict(Counter(c["decision"] for c in records)) == expected
        and len(deltas) == expected_differences
        and frames
        and deltas,
        "decisions",
    )
    tables._append(db, "records", pd.DataFrame(records), create=True)
    tables._append(db, "delta_rows", pd.DataFrame(deltas), create=True)
    tables._append(db, "originals", pd.concat(frames, ignore_index=True), create=True)
    _create_views(db, version)
    return _stats(db, expected, records, expected_differences)


def run(settings, *, write=False, version=None, manifest=None):
    _require(
        type(write) is bool
        and write == (version is not None)
        and not (write and manifest is not None)
        and (manifest is None or (isinstance(manifest, str) and re.fullmatch("[a-f0-9]{64}", manifest))),
        "mode",
    )
    inputs = _inputs()
    current = fingerprint(inputs)
    _require(not write or version == current, "version")
    root = within_root(settings.reports, FOLDER)
    with exclusive_file_lock(root / "publish.lock") if write else nullcontext():
        anchor, reader, report, data = _sources(settings)

        def confirm():
            replay.store.confirm(settings, data)
            reader.confirm_unchanged()
            _require(inputs == _inputs() and report["rules"] == replay.run._rules(), "changed")

        with memory_database(threads=1, memory_limit="768MB") as db:
            records = replay.replay(settings, db, data, report, reader)
            summary = _stage(db, records, current, anchor, report["summary"]["new"]["different_minutes"])
            doc = dict(
                inputs=inputs,
                version=current,
                summary=summary,
                finished_comparison_at=report["finished_at"],
                **FLAGS,
            )
            result = base._publish(settings, db, within_root(root, current), doc, confirm, write, manifest)
    return doc | result


def status(settings, digest):
    """The workbench reads the exact compact manifest, never scans bars or advances a pointer."""
    _require(isinstance(digest, str) and re.fullmatch("[a-f0-9]{64}", digest), "digest")
    inputs = _inputs()
    version = fingerprint(inputs)
    path = f"reports/{FOLDER}/{version}/manifest.json"
    if not within_root(settings.warehouse, path).is_file():
        return None
    obj = PublicationReader(settings).json(dict(path=path, sha256=digest))
    checksum = obj.pop("payload_sha256")
    _require(
        checksum == fingerprint(obj)
        and obj["inputs"] == inputs
        and obj["version"] == version
        and set(obj["files"]) == set(tables.TABLES)
        and all(obj[k] == v and type(obj[k]) is type(v) for k, v in FLAGS.items()),
        "manifest",
    )
    return dict(version=version, parent=inputs["support"], summary=obj["summary"], **FLAGS)
