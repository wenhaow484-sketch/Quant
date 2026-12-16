"""独立保存已核查的历史证据和三项估值回放。正式目录及研究准入不变。"""

from datetime import date
import json
from pathlib import Path

from . import data_api, financial_bridge, lhb_history_review
from .config import within_root
from .infra.artifacts import file_reference
from .infra.database import memory_database
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.parquet import parquet_new
from .infra.publication import PublicationReader, update_pointer, write_object

KIND = "quality_reviews_v1"
DOMAINS = ("valuation", "lhb")


def _root(settings, domain):
    if domain not in DOMAINS:
        raise ValueError("unknown_review_domain")
    return within_root(settings.reports, KIND + "/" + domain)


def _current(settings, domain):
    path = _root(settings, domain) / "current.json"
    if not path.is_file():
        return None
    ref = json.loads(path.read_bytes())
    record = PublicationReader(settings).json(ref)
    if (record["kind"] != KIND or record["domain"] != domain or record["research_ready"] is not False
            or record["preopen_eligible"] is not False or fingerprint(record["inputs"]) != record["version"]):
        raise ValueError("invalid_review_release")
    return record | dict(manifest=ref)


def status(settings, domain):
    """Read only the signed summary. Its date and sources never follow a newer release silently."""
    current = _current(settings, domain)
    if not current:
        return None
    return {k: current[k] for k in ("domain", "through", "version", "manifest", "summary",
                                    "preopen_eligible", "research_ready")}


def _verified_copy(settings, frame, path):
    if not path.is_file():
        parquet_new(frame, path)
    with memory_database() as db:
        db.register("expected", frame)
        columns = [r[0] for r in db.execute(
            "select * from read_parquet(?, hive_partitioning=false) limit 0", [str(path)]).description]
        total = db.execute("select count(*) from read_parquet(?, hive_partitioning=false)", [str(path)]).fetchone()[0]
        if total != len(frame) or columns != list(frame):
            raise ValueError("valuation_readback_mismatch")
        # Keep the comparison bounded even for a wide, multi-month panel. The
        # global count also detects an orphan on an otherwise unexamined date.
        dated = "trade_date" in frame
        where = "where trade_date is not distinct from ?" if dated else ""
        days = frame.trade_date.drop_duplicates().tolist() if dated else [None]
        for day in days:
            times = [day] if dated else []
            for left, right in (("src", "stored"), ("stored", "src")):
                bad = db.execute(f"""
                    with src as (select * from expected {where}),
                    stored as (select * from read_parquet(?, hive_partitioning=false) {where})
                    select count(*) from (select * from {left} except all select * from {right})
                """, [*times, str(path), *times]).fetchone()[0]
                if bad:
                    raise ValueError("valuation_readback_mismatch")
    return file_reference(settings, path)


def _assert_current(settings, domain, report):
    if domain == "valuation":
        sources = data_api.freeze_snapshot(settings, domains=("daily", "financial_pit"))
        if sources["sha256"] != report["snapshot_sha256"]:
            raise ValueError("valuation_snapshot_changed")
        return sources
    refs = lhb_history_review.manifest_refs(settings, report["first"], report["last"])
    if fingerprint(refs) != report["manifest_set_sha256"]:
        raise ValueError("lhb_reviews_changed")
    return dict(manifest_set_sha256=report["manifest_set_sha256"])


def _build(settings, domain, through):
    if domain == "valuation":
        frame, report = financial_bridge.financial_bridge(settings, through=through)
        if (report["research_ready"] is not False or report["prospective"] is not False
                or len(frame) != report["total"]["rows"] or frame.empty
                or frame.duplicated(financial_bridge.KEY).any()):
            raise ValueError("invalid_valuation_audit")
        total = report["total"]
        small = dict(rows=len(frame), sessions=total["sessions"],
                     present=total["historical_replay"]["joint"]["present"],
                     before_cutoff=total["joint_with_timely_receipts"],
                     unavailable_features=report["unavailable_features"])
        return frame, report, small
    report = lhb_history_review.review(settings, last=through, detail=True)
    if report["preopen_eligible"] is not False:
        raise ValueError("lhb_not_a_retrospective_audit")
    small = dict(rows=report["counts"]["events"], sessions=report["sessions"],
                 unresolved=report["counts"]["unresolved_events"], missing_days=len(report["missing"]),
                 unlinked=len(report["unlinked_rows"]), available_at=report["counts"]["available_at"])
    return None, report, small


def publish(settings, domain, through):
    """Publish immutable outputs before advancing a separate review-only pointer."""
    through = date.fromisoformat(through).isoformat()
    root = _root(settings, domain)
    files = ["quality_reviews.py"] + (["financial_bridge.py", "financial_bridge_labels.py",
             "closing_finance.py", "closing_finance_sources.py", "forward_finance_inputs.py"]
             if domain == "valuation" else ["lhb_history_review.py"])
    implementation = {name: sha256(Path(__file__).with_name(name)) for name in files}
    with exclusive_file_lock(root / "publish.lock"):
        previous = _current(settings, domain)
        if previous and through < previous["through"]:
            raise ValueError("review_cutoff_regression")
        frame, report, summary = _build(settings, domain, through)
        sources = _assert_current(settings, domain, report)
        report = json.loads(json.dumps(report, allow_nan=False))
        sources = json.loads(json.dumps(sources, allow_nan=False))
        inputs = dict(domain=domain, through=through, sources=sources, implementation=implementation,
                      audit=write_object(settings, root / "evidence", report))
        version = fingerprint(inputs)
        data = None
        if frame is not None:
            data = _verified_copy(settings, frame, root / "valuations" / (version + ".parquet"))
        prior = previous["manifest"] if previous else None
        if previous and previous["version"] == version:
            if previous["data"] != data or previous["summary"] != summary:
                raise ValueError("inconsistent_repeated_review")
            _assert_current(settings, domain, report)
            return status(settings, domain)
        record = dict(kind=KIND, domain=domain, through=through, inputs=inputs, version=version,
                      previous=prior, summary=summary, data=data, research_ready=False, preopen_eligible=False)
        ref = write_object(settings, root / "releases", record)
        reader = PublicationReader(settings)
        if reader.json(ref) != record or reader.json(inputs["audit"]) != report:
            raise ValueError("quality_review_readback_mismatch")
        if data:
            reader.file(data)
        if any(sha256(Path(__file__).with_name(name)) != h for name, h in implementation.items()):
            raise ValueError("review_implementation_changed")
        _assert_current(settings, domain, report)
        update_pointer(root / "current.json", ref)
        return status(settings, domain)
