"""Immutable monthly Parquet releases and the local read-only Dragon/Tiger catalog."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import time

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .lake import quote, sha256
from .lhb_collect import END, START, folder, universe
from .lhb_quality import SCHEMAS, quality_day
from .lhb_recheck import merge_supplements
from .lhb_source import DETAIL, FIELDS, KIND, LIST, read_frame
from .locking import connect_duckdb_with_retry, exclusive_catalog_lock, exclusive_file_lock
from .market_factor_store import update_pointer, write_object
from .market_month import file_reference
from .minute_evidence import billing_today
from .published_experiments import PublicationReader
from .request_control import FUND_MODULE

RULE = "lhb-events-seats-v1"


def db_path(settings):
    return settings.state / (KIND + ".duckdb")


@contextmanager
def catalog(settings, *, readonly=True):
    path = db_path(settings)
    if readonly:
        db = connect_duckdb_with_retry(path, read_only=True, timeout=5.0, interval=0.1)
        try:
            yield db
        finally:
            db.close()
        return
    with exclusive_catalog_lock(path):
        db = connect_duckdb_with_retry(path, read_only=False, timeout=5.0, interval=0.1)
        try:
            yield db
        finally:
            db.close()


def persist_table(db, schema, rows, target):
    if not target.exists():
        frame = pd.DataFrame(rows, columns=list(schema), dtype=object)
        db.register("lhb_staged_rows", frame)
        fields = ",".join(f'cast("{k}" as {t}) as "{k}"' for k, t in schema.items())
        target.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=target.parent, suffix=".part", delete=False) as tmp:
            partial = Path(tmp.name)
        try:
            db.execute(
                "copy (select "
                + fields
                + " from lhb_staged_rows) to "
                + quote(partial)
                + " (format parquet,compression zstd)"
            )
            os.replace(partial, target)
        finally:
            db.unregister("lhb_staged_rows")
            partial.unlink(missing_ok=True)
    actual = db.execute("select count(*) from read_parquet(?)", [str(target)]).fetchall()[0][0]
    if actual != len(rows):
        raise ValueError("lhb_parquet_readback_mismatch")
    return actual


def register(settings, month, ref, doc):
    reader = PublicationReader(settings)
    with catalog(settings, readonly=False) as db:
        db.begin()
        db.execute("""create table if not exists lhb_months(month varchar primary key,version varchar,
          manifest_path varchar,manifest_sha256 varchar,lhb_events varchar,lhb_seats varchar,lhb_coverage varchar)""")
        db.execute("create table if not exists lhb_month_history as select * from lhb_months where false")
        old = db.execute("select version from lhb_months where month=?", [month]).fetchall()
        if old and old[0][0] != doc["version"]:
            db.execute("insert into lhb_month_history select * from lhb_months where month=?", [month])
        values = [month, doc["version"], ref["path"], ref["sha256"]]
        values += [str(reader.file(doc["files"][name])) for name in SCHEMAS]
        db.execute("insert or replace into lhb_months values (?,?,?,?,?,?,?)", values)
        for name in SCHEMAS:
            paths = db.execute(f"select {name} from lhb_months order by month").fetchall()
            source = ",".join(quote(r[0]) for r in paths)
            db.execute(
                f"create or replace view {name} as select * from read_parquet([{source}], hive_partitioning=false,union_by_name=true)"
            )
            n = db.execute(
                f"""select count(*) from {name} where trade_date>=cast(? as date)
                and trade_date<cast(? as date)+interval 1 month""",
                [month + "-01"] * 2,
            ).fetchall()[0][0]
            if n != doc["counts"][name]:
                raise ValueError("lhb_catalog_readback_mismatch")
        db.commit()


def latest_day(reader, current, incoming):
    """Replaying an earlier full month must preserve changes published for a single day."""
    if not current:
        return incoming
    if current["universe"] != incoming["universe"]:
        raise ValueError("lhb_conflicting_frozen_universe")
    receipts = {}
    supplements = {}
    for method in FIELDS:
        old = current["receipts"][method]
        new = incoming["receipts"][method]
        chosen = incoming
        if old != new:
            old_at = datetime.fromisoformat(reader.json(old)["observed_at"])
            new_at = datetime.fromisoformat(reader.json(new)["observed_at"])
            if old_at == new_at:
                raise ValueError("lhb_conflicting_same_time_revision")
            if old_at > new_at:
                chosen = current
        receipts[method] = chosen["receipts"][method]
        evidence = chosen.get("supplements", {}).get(method)
        if old == new and not evidence:
            evidence = current.get("supplements", {}).get(method)
        if evidence:
            supplements[method] = evidence
    merged = dict(universe=incoming["universe"], receipts=receipts)
    if supplements:
        merged["supplements"] = supplements
    return merged


def publish_month(settings, month, ref):
    with exclusive_file_lock(settings.state / (KIND + ".publish.lock"), timeout=30):
        reader = PublicationReader(settings)
        captured = reader.json(ref)
        if (
            captured["month"] != month
            or not captured["days"]
            or any(d[:7] != month for d in captured["days"])
        ):
            raise ValueError("lhb_wrong_capture_month")
        days = {}
        prior = None
        if db_path(settings).is_file():
            with catalog(settings) as db:
                if db.execute(
                    "select count(*) from duckdb_tables() where table_name='lhb_months'"
                ).fetchall()[0][0]:
                    found = db.execute(
                        "select manifest_path,manifest_sha256 from lhb_months where month=?", [month]
                    ).fetchall()
                    if found:
                        prior = reader.json(dict(path=found[0][0], sha256=found[0][1]))
                        days.update(prior["days"])
        for day, incoming in captured["days"].items():
            days[day] = latest_day(reader, days.get(day), incoming)
        version = fingerprint(
            dict(
                rule=RULE,
                days=days,
                pilot=captured["pilot"],
                quality_source=sha256(Path(__file__).with_name("lhb_quality.py")),
                merge_source=sha256(Path(__file__).with_name("lhb_recheck.py")),
            )
        )
        if prior and version == prior["version"]:
            for item in prior["files"].values():
                reader.file(item)
            return prior["counts"]
        tables = {k: [] for k in SCHEMAS}
        with duckdb.connect(config={"threads": 1}) as db:
            for day, planned in sorted(days.items()):
                pool = universe(settings, db, day, planned["universe"])
                receipts = {m: (r, reader.json(r)) for m, r in planned["receipts"].items()}
                if set(receipts) != set(FIELDS):
                    raise ValueError("lhb_missing_day_receipt")
                frames = {}
                for method, (r, rec) in receipts.items():
                    if rec["method"] != method or rec["params"] != {
                        "start_date": day.replace("-", ""),
                        "end_date": day.replace("-", ""),
                    }:
                        raise ValueError("lhb_wrong_monthly_receipt")
                    reader.file(rec["wire"])
                    frames[method], rec = merge_supplements(
                        settings,
                        db,
                        read_frame(settings, rec, db),
                        r,
                        rec,
                        planned.get("supplements", {}).get(method, []),
                    )
                    receipts[method] = (r, rec)
                grouped = quality_day(day, pool, frames, receipts)
                for k, v in grouped.items():
                    tables[k].extend(v)
            files, counts = {}, {}
            for name, schema in SCHEMAS.items():
                path = settings.core / KIND / month / version / (name + ".parquet")
                counts[name] = persist_table(db, schema, tables[name], path)
                files[name] = file_reference(settings, path)
        doc = dict(
            month=month,
            version=version,
            rule=RULE,
            days=days,
            pilot=captured["pilot"],
            files=files,
            counts=counts,
        )
        manifest = write_object(settings, folder(settings) / "releases" / month, doc)
        register(settings, month, manifest, doc)
        return counts


def _rows(db, sql, args=()):
    result = db.execute(sql, args)
    columns = [c[0] for c in result.description]
    return [dict(zip(columns, r)) for r in result.fetchall()]


def status(settings, *, billing=True):
    run = folder(settings) / "run.json"
    info = dict(
        run=json.loads(run.read_bytes()) if run.exists() else None,
        months=0,
        sessions=0,
        events=0,
        seats=0,
        empty_unverified=0,
        flagged=0,
        unmatched=0,
        ambiguous=0,
        first=None,
        last=None,
    )
    if db_path(settings).exists():
        with catalog(settings) as db:
            info.update(
                _rows(
                    db,
                    """select count(distinct trade_date) sessions,min(trade_date) first,
                max(trade_date) last, sum(target_rows) filter(where method=?) as events,
                sum(target_rows) filter(where method=?) as seats, countif(state='empty_unverified') empty_unverified,
                sum(flagged_rows) flagged,sum(unmatched_rows) unmatched,sum(ambiguous_rows) ambiguous,
                (select count(*) from lhb_months) as "months" from lhb_coverage""",
                    [LIST, DETAIL],
                )[0]
            )
            if any(row[0] == "placeholder_rows" for row in db.execute("describe lhb_coverage").fetchall()):
                info["placeholders"] = db.execute(
                    "select coalesce(sum(placeholder_rows),0) from lhb_coverage"
                ).fetchall()[0][0]
    if billing:
        usage = billing_today(settings)
        info["billing"] = usage["modules"].get(FUND_MODULE, {})
        info["account"] = usage.get("account", {})
    hold = folder(settings) / "supplier_limit.json"
    if hold.is_file():
        info["supplier_limit"] = json.loads(hold.read_bytes())
    return info


def query(settings, *, day=None, symbol=None, first=START, last=END):
    if day:
        first = last = date.fromisoformat(day).isoformat()
    if not first or not last or date.fromisoformat(first) > date.fromisoformat(last):
        raise ValueError("invalid_lhb_query_range")
    clauses, args = ["trade_date between ? and ? "], [first, last]
    if symbol:
        symbol = symbol.strip().upper()
        if not re.fullmatch(r"[0-9]{6}(?:\.(?:SH|SZ))?", symbol):
            raise ValueError("invalid_lhb_query_code")
        clauses.append("stock_code=?" if len(symbol) > 6 else "left(stock_code,6)=?")
        args.append(symbol)
    elif not day:
        raise ValueError("select_lhb_day_or_security")
    where = " where " + " and ".join(clauses)
    # Render explicit UTC strings in clients, including installations without Python pytz.
    fields = """* replace (strftime(received_at at time zone 'UTC','%Y-%m-%dT%H:%M:%S.%fZ') as received_at,
        strftime(available_at at time zone 'UTC','%Y-%m-%dT%H:%M:%S.%fZ') as available_at)"""
    with catalog(settings) as db:
        db.begin()
        result = dict(
            events=_rows(
                db,
                "select "
                + fields
                + " from lhb_events"
                + where
                + " order by trade_date desc,stock_code,type,source_row",
                args,
            ),
            seats=_rows(
                db,
                "select "
                + fields
                + " from lhb_seats"
                + where
                + " order by trade_date desc,stock_code,type,side,rank,source_row",
                args,
            ),
            coverage=_rows(
                db,
                "select * from lhb_coverage where trade_date between ? and ? order by trade_date desc,method",
                [first, last],
            )
            if day
            else [],
        )
        result["versions"] = _rows(
            db,
            "select month,version,manifest_sha256 from lhb_months where month between ? and ? order by month",
            [first[:7], last[:7]],
        )
        db.commit()
        return result


def verify(settings, first=START, last=END):
    from .lhb_collect import plan

    frozen = plan(settings, first, last)
    reader = PublicationReader(settings)
    with catalog(settings) as db:
        db.begin()
        parts = _rows(db, "select * from lhb_months order by month")
        for part in parts:
            if not first[:7] <= part["month"] <= last[:7]:
                continue
            doc = reader.json(dict(path=part["manifest_path"], sha256=part["manifest_sha256"]))
            if doc["version"] != part["version"]:
                raise ValueError("lhb_wrong_selected_version")
            for name, ref in doc["files"].items():
                if reader.file(ref).resolve() != Path(part[name]).resolve():
                    raise ValueError("lhb_selected_file_differs")
        args = [first, last]
        cov = _rows(db, "select * from lhb_coverage where trade_date between ? and ?", args)
        daykeys = {(str(r["trade_date"]), r["method"]) for r in cov}
        expected = {(day, m) for day in frozen["days"] for m in FIELDS}
        missing = sorted(expected - daykeys)
        if len(daykeys) != len(cov) or daykeys - expected:
            raise ValueError("lhb_coverage_extra_or_duplicate")
        for name, m in (("lhb_events", LIST), ("lhb_seats", DETAIL)):
            counts = dict(
                db.execute(
                    f"""select trade_date,count(*) from {name}
                where trade_date between ? and ? group by 1""",
                    args,
                ).fetchall()
            )
            for r in cov:
                if r["method"] == m and (
                    counts.get(r["trade_date"], 0) != r["target_rows"]
                    or r["target_rows"] + r["outside_scope"] != r["raw_rows"]
                    or (
                        r.get("primary_rows") is not None
                        and r["primary_rows"] + r["supplement_rows"] != r["raw_rows"]
                    )
                ):
                    raise ValueError("lhb_daily_counts_mismatch")
        invalid = db.execute(
            """select count(*) from lhb_seats s left join lhb_events e
          on s.trade_date=e.trade_date and s.event_id=e.event_id and s.stock_code=e.stock_code
          where s.trade_date between ? and ? and s.event_match='matched' and e.event_id is null""",
            args,
        ).fetchall()[0][0]
        if invalid:
            raise ValueError("lhb_orphan_matched_seats")
        versions = {p["month"]: p["manifest_sha256"] for p in parts if first[:7] <= p["month"] <= last[:7]}
        legacy = compare_prior_sample(settings, db, first, last)
        db.commit()
    return dict(
        expected_sessions=len(frozen["days"]),
        verified_interface_days=len(cov),
        missing=missing,
        empty_unverified=[
            (str(r["trade_date"]), r["method"]) for r in cov if r["state"] == "empty_unverified"
        ],
        source_rows=sum(r["raw_rows"] for r in cov),
        target_rows=sum(r["target_rows"] for r in cov),
        unmatched=sum(r["unmatched_rows"] for r in cov),
        ambiguous=sum(r["ambiguous_rows"] for r in cov),
        placeholders=sum(r.get("placeholder_rows") or 0 for r in cov),
        prior_sample=legacy,
        versions=versions,
    )


def compare_prior_sample(settings, db, first, last):
    """Compare the registered six-security 2023 sample on the dates both sources cover."""
    from collections import Counter

    base = settings.raw / "pandadata" / LIST
    key = "f187715d85c794a4db400f00211c456ed0632cfaf559573496819059c8ca23e2"
    for manifest in sorted(base.glob("year=*/month=*/*/manifest.json")):
        record = json.loads(manifest.read_bytes())
        if record.get("request_key") == key:
            break
    else:
        return {"state": "sample_unavailable"}
    reader = PublicationReader(settings)
    ref = {"path": record["parquet_path"], "sha256": record["parquet_sha256"]}
    path = reader.file(ref)
    days = {
        r[0]
        for r in db.execute(
            """select strftime(trade_date,'%Y%m%d') from lhb_coverage
            where method=? and year(trade_date)=2023 and trade_date between ? and ?""",
            [LIST, first, last],
        ).fetchall()
    }
    old = db.execute(
        "select "
        + ",".join('"' + k + '"' for k in FIELDS[LIST])
        + " from read_parquet(?,hive_partitioning=false)",
        [str(path)],
    ).fetchall()
    symbols = record["params"]["symbol"]
    new = db.execute(
        """select stock_code,strftime(trade_date,'%Y%m%d'),type,reason,amount,volume,
        amplitude,change_rate,deviation,turnover,strftime(start_date,'%Y%m%d'),strftime(end_date,'%Y%m%d')
        from lhb_events where year(trade_date)=2023 and trade_date between ? and ? and stock_code in
        (select unnest(?))""",
        [first, last, symbols],
    ).fetchall()
    expected = Counter(r for r in old if r[1] in days)
    actual = Counter(new)
    return dict(
        source=ref,
        old_rows=len(old),
        comparable_old_rows=expected.total(),
        exact_rows=(expected & actual).total(),
        missing_or_changed=(expected - actual).total(),
        new_or_changed=(actual - expected).total(),
        compared_sessions=len(days),
    )


def save_verification(settings, first, last):
    report = verify(settings, first, last)
    root = folder(settings) / "acceptance"
    ref = write_object(settings, root / "versions", report)
    update_pointer(root / (first + "_" + last + ".json"), ref)
    return dict(
        expected_sessions=report["expected_sessions"],
        verified_interface_days=report["verified_interface_days"],
        missing_interface_days=len(report["missing"]),
        empty_interface_days=len(report["empty_unverified"]),
        placeholders=report["placeholders"],
        prior_sample=report["prior_sample"],
        report=ref,
    )
