"""Independent historical aggregation of fully reconciled, traded-minute OHLC. No catalog writes."""

from collections import Counter
from datetime import date, datetime
from pathlib import Path
import re

import pandas as pd

from . import minute_conflicts as audit
from . import minute_opening, minute_source
from .config import within_root
from .infra.artifacts import file_reference, json_new
from .infra.database import memory_database
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader
from .minute_catalog import partitions
from .minute_quality import immutable_parquet
from .minute_source import KIND, METHODS, PRICE

CONTRACT = "minute-traded-ohlc-v1"
COUNT = "ths_trans_num_stock"
PAIRED = "paired_minute_counts_only"
INDEPENDENT = "ifind_daily_count_verified"


def _scope(settings, reader, digest):
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("invalid_conflict_report_sha256")
    path = within_root(settings.reports, f"{KIND}/conflicts_v1/ranges/{digest}.json")
    ref = dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=digest)
    report = reader.json(ref)
    start, end = report["start"], report["through"]
    if (report["contract"] != audit.CONTRACT or report["research_ready"] is not False
            or report["registered_only"] is not True or report["next_day"] is not None
            or date.fromisoformat(start).isoformat() != start or date.fromisoformat(end).isoformat() != end
            or start > end or not report["days"]
            or not report["registered_days"] == report["reviewed_days"] == len(report["days"])):
        raise ValueError("invalid_or_incomplete_conflict_report")
    parts = list(reversed(partitions(settings, start, end)))
    if ([(p["day"], p["ref"]) for p in parts] != [(d["day"], d["source"]) for d in report["days"]]):
        raise ValueError("stale_conflict_report")
    return ref, report, parts


def _replay_day(settings, db, reader, day, part, rules):
    stamp = part["day"]
    inputs = dict(contract=audit.CONTRACT, day=stamp, rules=rules, source=part["ref"],
                  source_version=part["version"])
    version = fingerprint(inputs)
    expected = within_root(settings.reports, f"{KIND}/conflicts_v1/{stamp[:7]}/{stamp}/{version}/manifest.json")
    if day["version"] != version or reader.file(day["manifest"]) != expected:
        raise ValueError("wrong_conflict_day_version:" + stamp)
    doc = reader.json(day["manifest"])
    digest = doc.pop("payload_sha256")
    if (doc["inputs"] != inputs or doc["version"] != version or doc["research_ready"] is not False
            or digest != fingerprint(doc)):
        raise ValueError("invalid_conflict_day:" + stamp)

    # 不依赖台账的建议值、文件时间或状态标签。按冻结日线、原始回执和覆盖表重算，覆盖整日两种口径。
    source = PublicationReader(settings)
    replay = audit._measure_day(settings, db, source, part)
    actual = {v["path"]: v["sha256"] for v in source.inputs.values()}
    claimed = {p["path"]: p["sha256"] for p in doc["pins"]}
    if (len(claimed) != len(doc["pins"]) or claimed != actual
            or fingerprint(replay) != fingerprint(doc["evidence"])
            or doc["summary"] != audit._summary([part], replay["rows"])):
        raise ValueError("conflict_evidence_does_not_replay:" + stamp)
    return replay, source


def _one(records, key, value):
    matches = [r for r in records if r[key] == value]
    if len(matches) != 1:
        raise ValueError("ambiguous_ifind_daily_count")
    return matches[0]


def _count_proof(reader, evidence, row):
    """A previous independent plain review attests to the daily count, not minute timing or post prices."""
    plain = row["adjustments"]["plain"]
    review = plain.get("existing_review")
    if not review:
        return None
    day, code = row["trade_date"], row["stock_code"]
    proof = evidence["opening_review"]
    comparison = reader.json(proof["comparison"])
    group = _one(comparison["days"], "day", day)
    item = _one(group["records"], "stock_code", code)
    ref = group["receipts"]["basic_data_service"]
    receipt = reader.json(ref)
    query, result = receipt["query"], receipt["result"]
    observed = audit._published_at(receipt["observed_at"])
    codes = query["codes"].split(",")
    table = _one(result["tables"], "thscode", code)
    trades = plain["sum_trades"]
    if (group["parent"] != proof["parent"] or item["security_id"] != row["security_id"]
            or item["raw"] != plain["source"]["receipt"] or item["reasons"]
            or not (item["daily_trades"] == item["ifind_daily_trades"] == review["daily_trades"] == trades)
            or receipt["endpoint"] != "basic_data_service" or result["errorcode"] != 0
            or query["indipara"] != [dict(indicator=COUNT, indiparams=[day])]
            or codes.count(code) != 1 or table["table"][COUNT] != [trades]
            or not datetime.fromisoformat(day + "T15:00:00+08:00") <= observed
            <= audit._published_at(evidence["published_at"])):
        raise ValueError("invalid_ifind_daily_count:" + day + ":" + code)
    return ref


def _candidate(row):
    if row["category"] != "leading_empty_quotes":
        return False
    plain, post = (row["adjustments"][a] for a in METHODS)
    if (not row["price_conflicts"] or row["reasons"] or row["decision"] != "needs_independent_review"
            or row["raw_minute_amount_differences"] != 0 or row["raw_minute_count_differences"] != 0
            or not plain["shares_verified"] or not plain["cny_verified"]
            or abs(plain["sum_vol"] - row["daily_shares"]) > 1e-6
            or abs(plain["sum_amt"] - row["daily_cny"]) > 1
            or not plain["sum_trades"] == post["sum_trades"] > 0
            or not plain["leading_empty_minutes"] == post["leading_empty_minutes"] > 0):
        raise ValueError("unreconciled_minute_activity")
    for a, side in row["adjustments"].items():
        price = side["traded_ohlc"]
        tol = audit.TOLERANCE[a]
        if (side["reasons"] or side["remaining_differences"] or side["tolerance"] != tol
                or not side["coverage_rows"] == side["raw_rows"] == 240
                or side["suffix_ohlc"] != price or audit._different(price, side["daily_ohlc"], tol)
                or (a == "post" and audit._different(price, side["frozen_open_close"], tol))
                or (a in row["price_conflicts"] and row["suggested_daily_ohlc"][a] != price)):
            raise ValueError("unreconciled_minute_ohlc:" + a)
    return True


def _records(reader, day, evidence, row):
    good = _candidate(row)
    count_ref = _count_proof(reader, evidence, row) if good else None
    basis = (INDEPENDENT if count_ref else PAIRED) if good else "not_applied"
    for a, side in row["adjustments"].items():
        # 对照口径保留其既有状态。两种原始量的单位不同，双口径一致仅指成交笔数及原生金额。
        raw = (side["source"] or {}).get("receipt", {})
        values = dict(
            trade_date=row["trade_date"], security_id=row["security_id"], stock_code=row["stock_code"],
            adjustment=a, original_status=side["status"], price_conflict=a in row["price_conflicts"],
            category=row["category"], decision="historical_aggregate_only" if good else "quarantined",
            reasons=",".join(row["reasons"]), research_ready=False, independent_review_required=True,
            count_basis=basis, ifind_count_receipt_path=(count_ref or {}).get("path"),
            ifind_count_receipt_sha256=(count_ref or {}).get("sha256"),
            ifind_daily_trades=side["sum_trades"] if count_ref else None,
            existing_plain_review=(row["adjustments"]["plain"].get("existing_review") or {}).get("method"),
            leading_empty_minutes=side.get("leading_empty_minutes"), first_traded_at=side.get("first_traded_at"),
            last_traded_at=side.get("last_traded_at"), raw_rows=side.get("raw_rows"),
            raw_sum_volume=side.get("sum_vol"), raw_sum_amount=side.get("sum_amt"),
            raw_sum_trades=side.get("sum_trades"), daily_shares=row["daily_shares"], daily_cny=row["daily_cny"],
            tolerance=side["tolerance"], raw_receipt_path=raw.get("path"), raw_receipt_sha256=raw.get("sha256"),
            source_sha256=day["source"]["sha256"], evidence_version=day["version"],
            evidence_path=day["manifest"]["path"], evidence_sha256=day["manifest"]["sha256"],
        )
        for k in PRICE:
            original = side["original_ohlc"][k]
            result = side["traded_ohlc"][k] if good else None
            values["original_" + k] = original
            values["reference_" + k] = (side["daily_ohlc"] or {}).get(k)
            values["traded_" + k] = result
            values["delta_" + k] = result - original if good else None
        yield values


def _stage(db, rows):
    # 显式类型保证只有隔离项时，派生价、差值、回执也有稳定的可空列类型。
    if not rows:
        raise ValueError("empty_conflict_scope")
    keys = {(r["trade_date"], r["stock_code"], r["adjustment"]) for r in rows}
    if len(keys) != len(rows):
        raise ValueError("duplicate_traded_ohlc_key")
    types = {
        "DATE": {"trade_date"},
        "TIMESTAMP": {"first_traded_at", "last_traded_at"},
        "BOOLEAN": {"price_conflict", "research_ready", "independent_review_required"},
        "BIGINT": {"raw_rows", "raw_sum_trades", "leading_empty_minutes", "ifind_daily_trades"},
        "DOUBLE": {"raw_sum_volume", "raw_sum_amount", "daily_shares", "daily_cny", "tolerance"} |
                  {p + k for p in ("original_", "reference_", "traded_", "delta_") for k in PRICE},
    }
    mapping = {key: kind for kind, fields in types.items() for key in fields}
    columns = ",".join(f'cast("{k}" as {mapping.get(k, "VARCHAR")}) as "{k}"' for k in rows[0])
    db.register("incoming", pd.DataFrame(rows))
    db.execute(f"create temp table staged as select {columns} from incoming")


def _readback(db, path):
    actual = db.execute("describe select * from read_parquet(?,hive_partitioning=false)", [str(path)]).fetchall()
    expected = db.execute("describe staged").fetchall()
    if actual != expected:
        raise ValueError("traded_ohlc_schema_mismatch")
    diff = db.execute(
        """with saved as (select * from read_parquet(?,hive_partitioning=false)),
           diff as ((from saved except all from staged) union all (from staged except all from saved))
           select count(*) from diff""", [str(path)],
    ).fetchone()[0]
    if diff:
        raise ValueError("traded_ohlc_readback_mismatch")


def _summary(report, rows):
    # 双口径共用一份证券日计数，区分原来就通过的对照口径与异常口径。
    days = [r for r in rows if r["adjustment"] == "plain"]
    universe = report["summary"]["security_days"]
    eligible = [r for r in days if r["decision"] == "historical_aggregate_only"]
    return dict(
        security_days=universe, affected=len(days), rows=len(rows), aggregated=len(eligible),
        aggregate_ratio=len(eligible) / universe, quarantined=len(days) - len(eligible),
        quarantined_ratio=(len(days) - len(eligible)) / universe,
        categories=dict(Counter(r["category"] for r in days)),
        count_evidence=dict(Counter(r["count_basis"] for r in eligible)),
        aggregate_conflict_rows=dict(Counter(r["adjustment"] for r in rows
                                             if r["price_conflict"] and r["traded_open"] is not None)),
    )


def _publish(settings, db, folder, base, *, write, verify, confirm):
    path = within_root(folder, "manifest.json")
    reader = PublicationReader(settings)
    if path.is_file():
        ref = file_reference(settings, path)
        doc = reader.json(ref)
        data = doc.pop("data")
        if doc != base or reader.file(data).parent != folder:
            raise ValueError("traded_ohlc_version_conflict")
        _readback(db, reader.file(data))
        confirm()
        reader.confirm_unchanged()
        return dict(manifest=ref, data=data, reused=True)
    if verify:
        raise ValueError("missing_traded_ohlc_version")
    if not write:
        confirm()
        return dict(manifest=None, data=None, reused=False)
    folder.mkdir(parents=True, exist_ok=True)
    data_path = immutable_parquet(
        db, "select * from staged order by trade_date,stock_code,adjustment", folder / "aggregate.parquet"
    )
    data = file_reference(settings, data_path)
    _readback(db, reader.file(data))
    doc = base | dict(data=data)
    def ready():
        confirm()
        reader.confirm_unchanged()

    json_new(path, doc, before_publish=ready)
    ref = file_reference(settings, path)
    if reader.json(ref) != doc:
        raise ValueError("traded_ohlc_manifest_readback_mismatch")
    return dict(manifest=ref, data=data, reused=False)


def derive(settings, report_sha256, *, write=False, verify=False, details=False):
    """Reproduce a complete audit scope. Preview by default, verify an existing version, or publish explicitly."""
    if write and verify:
        raise ValueError("choose_one_traded_ohlc_action")
    reader = PublicationReader(settings)
    ref, report, parts = _scope(settings, reader, report_sha256)
    rules = {Path(m.__file__).name: sha256(m.__file__) for m in (audit, minute_source, minute_opening)}
    inputs = dict(contract=CONTRACT, producer_sha256=sha256(__file__), conflict_report=ref, rules=rules)
    version = fingerprint(inputs)
    folder = within_root(settings.reports, f"{KIND}/traded_ohlc_v1/{version}")
    rows, originals, files = [], [], {}
    with memory_database() as db:
        for day, part in zip(report["days"], parts, strict=True):
            evidence, source = _replay_day(settings, db, reader, day, part, rules)
            originals.extend(evidence["rows"])
            for item in evidence["rows"]:
                rows.extend(_records(source, day, evidence, item))
            for path, pin in source.inputs.items():
                if path in files and files[path][0] != pin["sha256"]:
                    raise ValueError("conflicting_historical_source_pin")
                files[path] = (pin["sha256"], audit._signature(path))
        if report["summary"] != audit._summary(parts, originals):
            raise ValueError("conflict_range_summary_mismatch")
        _stage(db, rows)
        base = dict(
            inputs=inputs, version=version, start=report["start"], through=report["through"],
            registered_days=len(parts), registered_only=True, research_ready=False, replaces_minutes=False,
            origin="PandaData_raw_minutes", summary=_summary(report, rows),
        )

        def confirm():
            reader.confirm_unchanged()
            for path, (digest, signature) in files.items():
                if audit._signature(path) != signature and sha256(path) != digest:
                    raise ValueError("traded_ohlc_source_changed")
            if parts != list(reversed(partitions(settings, report["start"], report["through"]))):
                raise ValueError("traded_ohlc_catalog_changed")

        def finish():
            return _publish(settings, db, folder, base, write=write, verify=verify, confirm=confirm)

        if write:
            with exclusive_file_lock(within_root(folder, "writer.lock")):
                result = finish()
        else:
            result = finish()
        return base | result | (dict(rows=rows) if details else {})
