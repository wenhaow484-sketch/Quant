"""核实估值复核实际使用的每日财务回执、历史三表、CSMAR 原件与十月锚点。"""

from __future__ import annotations

import json
from pathlib import Path

from . import data_api
from .config import PROJECT_ROOT
from .infra.hashing import fingerprint, sha256
from .infra.parquet import quote
from .target_recovery_queue import parent_months

MONTH = "2026-10"
TABLES = (
    "FS_Combas",
    "FS_Comins",
    "FS_Comscfd",
    "IAR_Rept",
    "IAR_Forecdt",
    "AEC_FinErrCrrct",
    "AEC_FinResAnn",
)
CONFIGS = (
    "financial_release_v1",
    "csmar_indicator_release_v1",
    "target_recovery_release_v1",
    "annual_recovery_release_v1",
    "profit_pilot_release_v1",
    "ml_complete_release_v9",
)


def _config(name):
    return PROJECT_ROOT / "config" / (name + ".json")


def _json(path):
    return json.loads(path.read_bytes())


def implementation():
    files = list(Path(__file__).parent.glob("financial_continuation*.py"))
    files += [
        PROJECT_ROOT / "scripts/financial_continuation.py",
        Path(__file__).with_name("target_recovery_queue.py"),
        Path(__file__).with_name("quality_reviews.py"),
    ]
    return {p.relative_to(PROJECT_ROOT).as_posix(): sha256(p) for p in files}


def current_inputs(settings):
    pointer = settings.reports / "quality_reviews_v1/valuation/current.json"
    return dict(
        valuation=_json(pointer),
        implementation=implementation(),
        config={name: sha256(_config(name)) for name in CONFIGS},
        snapshot=data_api.freeze_snapshot(settings, domains=("daily", "financial_pit"))["sha256"],
    )


def _bind(db, reader, name, ref):
    db.from_parquet(str(reader.file(ref)), hive_partitioning=False).create_view(name)


def _raw(reader, row):
    record = row["record"]
    meta = reader.json(dict(path=record["manifest_path"], sha256=record["manifest_sha256"]))
    if (
        record["batch_id"] != meta["batch_id"]
        or meta["method"] != row["task"]["method"]
        or meta["params"] != row["task"]["params"]
        or meta["fetched_at"] != row["fetched_at"]
    ):
        raise ValueError("financial_raw_receipt_mismatch")
    reader.file(dict(path=meta["parquet_path"], sha256=meta["parquet_sha256"]))
    return meta["batch_id"]


def _historical(db, reader):
    pins = _json(_config("financial_release_v1"))
    core = reader.json(pins["core"])
    if core["status"] != "complete" or core["cutoff"] != "2026-11-06":
        raise ValueError("unexpected_historical_financial_window")
    parts = {p["window"]: p for p in core["partitions"]}
    for table, window in (("prior_reports", "2024q1_2025q4"), ("main_reports", "2026q1_2026q3")):
        _bind(db, reader, table, parts[window]["file"])
    requests = reader.json(reader.json(core["dependencies"]["collection"])["collection"])
    batches = set()
    for row in requests["results"]:
        params = row["task"]["params"]
        if params["end_quarter"] in ("2025q4", "2026q3"):
            if row["status"] not in ("OK", "EMPTY") or params["is_latest"]:
                raise ValueError("incomplete_historical_financial_collection")
            batches.add(_raw(reader, row))
    observed = db.execute("""
        SELECT DISTINCT raw_batch_id FROM main_reports UNION SELECT DISTINCT raw_batch_id FROM prior_reports
    """).fetchall()
    if not {row[0] for row in observed} <= batches:
        raise ValueError("historical_report_without_raw")
    return pins["core"]


def _csmar(db, reader):
    pins = _json(_config("csmar_indicator_release_v1"))
    catalog = reader.json(pins["catalog"])
    wide = reader.json(pins["wide"])
    if wide["status"] != "complete" or catalog["dependencies"]["wide"] != pins["wide"]:
        raise ValueError("inconsistent_csmar_release")
    fields = {f["id"]: f for f in reader.json(catalog["outputs"]["fields"])}
    codes = {
        "FS_Combas": ("A001000000", "A002000000", "A003000000", "A003100000"),
        "FS_Comins": ("B001101000", "B002000000", "B002000101"),
        "FS_Comscfd": ("C001000000",),
    }
    if any(fields[f"csmar.{table}.{code}"]["unit"] != "元" for table in codes for code in codes[table]):
        raise ValueError("csmar_amount_unit_changed")
    defs = fields["csmar.AEC_FinResAnn.CorrectionType"]["source_definitions"]
    if not all("2.非财务项目更正" in d["definition"] for d in defs.values()) or not defs:
        raise ValueError("unknown_csmar_notice_type")
    archived = {ref["sha256"]: ref for ref in wide["archived"].values()}
    for name in TABLES:
        (part,) = wide["parts"][name].values()
        for key in ("csv", "des"):
            reader.file(archived[part["recipe"][key]])
        _bind(db, reader, name, part["parquet"])
    return pins["wide"]


def _ledger_raw(db, reader, ledgers):
    # 沿各版本实际引用的种子回溯，避免从另一批下载或目录最新文件拼接。
    seen, batches = set(), set()
    for ref in ledgers.values():
        while ref and ref["sha256"] not in seen:
            seen.add(ref["sha256"])
            item = reader.json(ref)
            if item["kind"] == "forward_finance_review_v1":
                checks = [reader.json(item["input_receipt"])["collection"]]
            elif item["kind"] == "closing_finance_v1":
                checks = item["version_checks"]
            else:
                raise ValueError("unknown_financial_ledger_seed")
            for check in checks:
                for row in reader.json(check)["results"]:
                    if row["task"]["method"] in ("get_fina_reports", "get_stock_disclosure_date"):
                        if row["status"] in ("OK", "EMPTY"):
                            batches.add(_raw(reader, row))
            ref = item.get("seed")
    observed = db.execute("SELECT DISTINCT batch_id FROM filings UNION SELECT DISTINCT batch_id FROM dates")
    if not {row[0] for row in observed.fetchall()} <= batches:
        raise ValueError("closing_ledger_without_raw")


def _ledgers(db, reader, closing, anchor, audit):
    ledgers, daily_paths = {}, []
    days = db.execute("""
        SELECT trade_date::DATE, min(finance_sha256), min(source_sha256), count(*),
            count(DISTINCT finance_sha256), count(DISTINCT source_sha256)
        FROM valuation GROUP BY 1 ORDER BY 1
    """).fetchall()
    for day, digest, source_sha, rows, nf, ns in days:
        item = closing["days"][str(day)]
        daily_paths.append(str(reader.file(item["data"])))
        source = reader.json(item["source"])
        ref = source["finance"]["source"]
        manifest = reader.json(ref)
        if (
            nf != 1
            or ns != 1
            or item["source"]["sha256"] != source_sha
            or ref["sha256"] != digest
            or source["trade_date"] != str(day)
            or item["summary"]["securities"] != rows
            or manifest["kind"] != "closing_finance_v1"
            or manifest["through"] < str(day)
            or manifest["anchor_month"] != anchor
            or manifest["anchor_panel"]["sha256"] != audit["upstream"]
            or manifest["statements"]["sha256"] != audit["statements"]
        ):
            raise ValueError("closing_ledger_lineage_mismatch")
        ledgers[digest] = ref
    db.from_parquet(daily_paths, hive_partitioning=False).create_view("closing_days")
    for table, key in (("filings", "versions"), ("dates", "disclosure_dates")):
        chunks = []
        for digest, ref in ledgers.items():
            path = reader.file(reader.json(ref)[key])
            chunks.append(f"SELECT {quote(digest)} AS ledger, * FROM read_parquet({quote(path)})")
        db.execute(f"CREATE TEMP VIEW {table} AS " + " UNION ALL BY NAME ".join(chunks))
    _ledger_raw(db, reader, ledgers)
    return list(ledgers.values())


def bind_sources(db, reader, pins, through):
    release = reader.json(pins["valuation"])
    links = release["inputs"]
    snap = links["sources"]
    audit = reader.json(links["audit"])
    if (
        release["kind"] != "quality_reviews_v1"
        or release["domain"] != "valuation"
        or release["version"] != fingerprint(links)
        or release["through"] != through
        or links["through"] != through
        or audit["through"] != through
        or release["research_ready"] is not False
        or release["preopen_eligible"] is not False
        or audit["research_ready"] is not False
        or audit["prospective"] is not False
        or snap["sha256"] != pins["snapshot"]
        or audit["snapshot_sha256"] != pins["snapshot"]
    ):
        raise ValueError("stale_or_invalid_valuation")
    _bind(db, reader, "valuation", release["data"])
    rows, start, end = db.execute(
        "SELECT count(*),min(trade_date)::DATE,max(trade_date)::DATE FROM valuation"
    ).fetchall()[0]
    if (
        rows != audit["total"]["rows"]
        or rows != release["summary"]["rows"]
        or not rows
        or str(end) != through
        or str(start) != "2026-11-02"
        or through > "2026-12-31"
    ):
        raise ValueError("unsupported_valuation_window")
    financial = snap["datasets"]["financial_pit"]
    daily = snap["datasets"]["daily"]
    old = reader.json(financial["canonical"])["months"][MONTH]
    anchor = old["upstream_target_recovery"]
    v9, _, annual = parent_months(reader)[MONTH]
    versions = audit["versions"]
    if (
        old["data"]["sha256"] != versions["anchor_data"]
        or daily["closing"]["sha256"] != versions["closing"]
        or financial["canonical"]["sha256"] != versions["canonical"]
        or financial["upstream"] != _json(_config("target_recovery_release_v1"))["panel"]
        or financial["upstream"]["sha256"] != versions["upstream"]
        or reader.json(anchor)["dependencies"]["parent"] != annual
        or reader.json(reader.json(financial["upstream"])["outputs"]["months"])[MONTH] != anchor
    ):
        raise ValueError("anchor_lineage_mismatch")
    _bind(db, reader, "old_features", old["data"])
    # 后续修复只改金额。行业模板、报告期与首披日沿用同一 V9 的底稿。
    _bind(db, reader, "old_calendar", reader.json(v9)["outputs"]["financial_inputs"])
    ledgers = _ledgers(db, reader, reader.json(daily["closing"]), anchor, versions)
    return dict(
        valuation_version=release["version"],
        rows=rows,
        ledgers=ledgers,
        anchor=old["data"],
        core=_historical(db, reader),
        csmar=_csmar(db, reader),
    )
