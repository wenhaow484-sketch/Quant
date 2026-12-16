"""独立的五项财务历史核算登记。任何本地候选均不作为 PIT 或盘前可用值。"""

from __future__ import annotations

from datetime import date
import json

from .config import within_root
from .financial_continuation_join import join_evidence
from .financial_continuation_rules import NAMES, calculate, summary
from .financial_continuation_sources import bind_sources, current_inputs
from .infra.database import memory_database
from .infra.hashing import fingerprint
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader, update_pointer, write_object
from .quality_reviews import _verified_copy

KIND = "financial_continuation_v1"
FLAGS = dict(research_ready=False, preopen_eligible=False, prospective=False)


def _root(settings):
    return within_root(settings.reports, KIND)


def _assert_unchanged(reader, pins):
    if pins != current_inputs(reader.settings):
        raise ValueError("financial_continuation_inputs_changed")
    # 按签名重新检查已读文件。配置、原件、基线和当日登记都不能在重算期间切换。
    for ref in list(reader.inputs.values()):
        reader.file(ref, data_root=ref["root"] == "data_root")


def _build(settings, through, *, materialize):
    reader = PublicationReader(settings)
    pins = current_inputs(settings)
    through = date.fromisoformat(through or reader.json(pins["valuation"])["through"]).isoformat()
    with memory_database(memory_limit="760MB") as db:
        sources = bind_sources(db, reader, pins, through)
        join_evidence(db)
        limits = calculate(db)
        counts, reasons = summary(db, sources["rows"], through, limits)
        frames = {}
        if materialize:
            frames["candidates"] = db.execute("SELECT * FROM review ORDER BY trade_date,stock_code").df()
            # 严格分开对外列和历史核对底稿。缺少增量更正及逐日封存证据时，任何值都不准入。
            empty = ",".join(f"NULL::DOUBLE AS {name}" for name in NAMES.values())
            frames["availability"] = db.execute(f"""
                SELECT trade_date,stock_code,security_id,correction_detail_unknown,correction_notice_unknown,
                    CASE WHEN correction_detail_unknown OR correction_notice_unknown
                        THEN 'correction_coverage_unknown' ELSE 'historical_review_only' END AS blocked_by,
                    {empty} FROM review ORDER BY trade_date,stock_code
            """).df()
    _assert_unchanged(reader, pins)
    refs = sorted(reader.inputs.values(), key=lambda x: (x["root"], x["path"]))
    inputs = dict(kind=KIND, through=through, pins=pins, sources=sources, files=refs)
    return reader, inputs, counts, reasons, frames


def _brief(record, ref=None):
    return dict(
        kind=KIND,
        through=record["through"],
        version=record["version"],
        manifest=ref,
        summary=record["summary"],
        **FLAGS,
    )


def audit(settings, *, through=None):
    """只读，默认不建立任何目录。"""
    _, inputs, counts, _, _ = _build(settings, through, materialize=False)
    return _brief(dict(through=inputs["through"], version=fingerprint(inputs), summary=counts))


def _read(settings, ref, *, verify_sources=False):
    reader = PublicationReader(settings)
    record = reader.json(ref)
    inputs = record["inputs"]
    counts = record["summary"]
    if (
        record["kind"] != KIND
        or inputs["kind"] != KIND
        or record["version"] != fingerprint(inputs)
        or record["through"] != inputs["through"]
        or counts["through"] != inputs["through"]
        or any(record[k] is not False or counts[k] is not False for k in FLAGS)
        or counts["joint_usable"] != 0
        or any(counts["factors"][n]["usable"] for n in NAMES.values())
    ):
        raise ValueError("invalid_financial_continuation_release")
    evidence = reader.json(record["evidence"])
    if evidence["version"] != record["version"] or evidence["summary"] != counts:
        raise ValueError("continuation_evidence_mismatch")
    for name in NAMES.values():
        reasons = evidence["reasons"][name]
        if (
            sum(reasons.values()) != counts["rows"]
            or reasons.get("local_recalculation_only", 0) != counts["factors"][name]["candidate"]
        ):
            raise ValueError("continuation_reason_count_mismatch")
    for key in ("candidates", "availability"):
        reader.file(record[key])
    if verify_sources:
        for source in inputs["files"]:
            reader.file(source, data_root=source["root"] == "data_root")
    return record


def _current(settings):
    pointer = _root(settings) / "current.json"
    return json.loads(pointer.read_bytes()) if pointer.is_file() else None


def status(settings, *, manifest=None, verify_sources=False):
    """只读指定不可变复核版。默认核对两份 Parquet 以及原因汇总。"""
    ref = manifest if manifest is not None else _current(settings)
    if ref is None:
        return None
    return _brief(_read(settings, ref, verify_sources=verify_sources), ref)


def publish(settings, *, through=None):
    """只在显式发布命令中调用。互斥写入，新文件核验完成后才切换独立指针。"""
    root = _root(settings)
    with exclusive_file_lock(root / "publish.lock"):
        prior = _current(settings)
        previous = _read(settings, prior) if prior else None
        if previous and through and date.fromisoformat(through).isoformat() < previous["through"]:
            raise ValueError("continuation_cutoff_regression")
        reader, inputs, counts, reasons, frames = _build(settings, through, materialize=True)
        if previous and inputs["through"] < previous["through"]:
            raise ValueError("continuation_cutoff_regression")
        version = fingerprint(inputs)
        if (
            set(frames) != {"candidates", "availability"}
            or any(len(frame) != counts["rows"] for frame in frames.values())
            or frames["availability"][list(NAMES.values())].notna().any().any()
        ):
            raise ValueError("continuation_unsafe_outputs")
        outputs = {
            key: _verified_copy(settings, frame, within_root(root, f"{key}/{version}.parquet"))
            for key, frame in frames.items()
        }
        details = dict(version=version, summary=counts, reasons=reasons)
        evidence = write_object(settings, root / "evidence", details)
        record = dict(
            kind=KIND,
            version=version,
            through=inputs["through"],
            inputs=inputs,
            evidence=evidence,
            summary=counts,
            previous=prior,
            **outputs,
            **FLAGS,
        )
        if previous and previous["version"] == version:
            if previous != record | dict(previous=previous["previous"]):
                raise ValueError("inconsistent_repeated_continuation")
            _assert_unchanged(reader, inputs["pins"])
            return _brief(previous, prior)
        ref = write_object(settings, root / "releases", record)
        if _read(settings, ref) != record or PublicationReader(settings).json(evidence) != details:
            raise ValueError("continuation_readback_mismatch")
        _assert_unchanged(reader, inputs["pins"])
        if prior != _current(settings):
            raise ValueError("continuation_pointer_changed")
        update_pointer(root / "current.json", ref)
        return status(settings)
