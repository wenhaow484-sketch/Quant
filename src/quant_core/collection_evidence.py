"""Pin reviewed, non-tradable evidence for the collection monitor, without moving production pointers."""
from datetime import datetime
import json
from pathlib import Path
import re

from . import collection_checks, collection_receipts, ths_history, ths_index_store
from .infra.artifacts import utc_now
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader, update_pointer, write_object

KIND = "collection_evidence_v1"
PATHS = {
    "traded": "reports/stock_minute_v1/traded_ohlc_v1",
    "resolution": "reports/stock_minute_v1/resolution_v1",
    "post": "reports/minute_post_repair/2024-06-26",
    "matched": "reports/stock_minute_v1/matched_v1",
    "dayreview": "reports/stock_minute_v1/day_review_v1",
    "bounds": "reports/stock_minute_v1/amount_bounds_v1",
    "labels": "mart/mature_label_bridge_v1",
    "late": "mart/label_witness_v1",
}


def as_ref(key, version, digest):
    if key not in PATHS or not all(re.fullmatch("[0-9a-f]{64}", v) for v in (version, digest)):
        raise ValueError("invalid_collection_pin")
    return dict(path=f"{PATHS[key]}/{version}/manifest.json", sha256=digest)


def _traded(reader, obj):
    audit = reader.json(obj["inputs"]["conflict_report"])
    reader.file(obj["data"])
    totals = obj["summary"]
    counts = totals["categories"]
    if (obj["research_ready"] is not False or obj["replaces_minutes"] is not False
            or obj["registered_only"] is not True or audit["through"] != obj["through"]
            or not (totals["aggregated"] + totals["quarantined"]
                    == totals["affected"] == sum(counts.values()) <= totals["security_days"])
            or totals["rows"] != totals["affected"] * 2
            or sum(totals["count_evidence"].values()) != totals["aggregated"]):
        raise ValueError("invalid_traded_summary")
    return dict(start=obj["start"], through=obj["through"], days=obj["registered_days"], **totals)


def _resolution(reader, obj):
    from .minute_resolution import _summarize

    source = obj["inputs"]["traded_manifest"]
    traded = reader.json(source)
    reader.file(obj["inputs"]["crosscheck_receipt"])
    proof = reader.json(obj["evidence"])
    rows = proof["rows"]
    totals = obj["summary"]
    if (obj["research_ready"] is not False or obj["replaces_minutes"] is not False
            or obj["registered_only"] is not True or obj["complete_external_evidence"] is not True
            or obj["daily_evidence_scope"] != "plain_only" or obj["source_version"] != traded["version"]
            or any(traded[k] != obj[k] for k in ("through", "start", "registered_days"))
            or proof["version"] != obj["version"] or proof["research_ready"] is not False
            or len({(r["day"], r["stock_code"]) for r in rows}) != len(rows)
            or any(r["research_ready"] is not False or r["minute_status"] != "unchanged" for r in rows)
            or totals["affected"] != traded["summary"]["affected"]
            or totals != _summarize(rows, traded["summary"]["security_days"])
            or totals["strict_daily_only"] > totals["openings"]
            or totals["openings"] + totals["close_quarantined"] + totals["historical_gap"] != len(rows)):
        raise ValueError("invalid_minute_resolution")
    return dict(start=obj["start"], through=obj["through"], days=obj["registered_days"], parent=source, **totals)


def _post(reader, obj):
    inputs = obj["inputs"]
    for field in ("parent", "receipt"):
        reader.file(inputs[field])
    for field in ("coverage", "post"):
        reader.file(obj["files"][field])
    coverage = obj["coverage"]
    if (obj["official"] is not False or obj["unresolved"] != 0 or inputs["day"] != "2024-06-26"
            or sum(coverage.values()) != inputs["requested"] or coverage["accepted"] * 240 != obj["accepted_rows"]
            or inputs["suspended"] + coverage["accepted"] != inputs["requested"]):
        raise ValueError("invalid_post_summary")
    return dict(through=inputs["day"], rows=inputs["requested"], accepted=coverage["accepted"],
                suspended=inputs["suspended"], accepted_rows=obj["accepted_rows"])


def _labels(reader, obj):
    reader.file(obj["data"])
    audit = obj["audit"]
    totals = audit["all_horizon_observations"]
    if (obj["research_ready"] is not False or obj["evaluation_only"] is not True
            or obj["kind"] != "mature_label_bridge_v1" or audit["kind"] != obj["kind"]
            or audit["research_ready"] is not False or audit["prospective"] is not False
            or audit["evaluation_only"] is not True or audit["executable_label_verified"] is not False
            or totals["valid"] + totals["missing"] != totals["rows"]
            or totals["original_valid"] + totals["added"] != totals["valid"]
            or totals["rows"] != audit["rows"] * len(audit["horizons"])):
        raise ValueError("invalid_label_summary")
    return dict(through=audit["through"], month=audit["month"], published_at=obj["published_at"],
                **{k: totals[k] for k in ("rows", "added", "valid", "missing")})


def _late(reader, obj):
    reader.file(obj["data"])
    audit = obj["audit"]
    totals = audit["all_horizon_observations"]
    inputs = audit["inputs"]
    base = reader.json(inputs["baseline"])
    baseline = _labels(reader, base)
    receipts = inputs["witnesses"]
    received = [datetime.fromisoformat(w["received_at"]) for w in receipts]
    if (obj["kind"] != "label_witness_v1" or audit["kind"] != obj["kind"] or not received
            or audit["prospective"] is not False or audit["evaluation_only"] is not True
            or obj["evaluation_only"] is not True or obj["research_ready"] is not False
            or audit["research_ready"] is not False or totals["prior_valid"] != baseline["valid"]
            or totals["valid"] + totals["missing"] != totals["rows"] or totals["rows"] != baseline["rows"]
            or not (datetime.fromisoformat(baseline["published_at"]) <= min(received) <= max(received)
                    <= datetime.fromisoformat(obj["derived_at"]) <= datetime.fromisoformat(obj["published_at"]))
            or set(inputs["plan"]["requests"]) != {w["request_key"] for w in receipts}
            or len(receipts) != len(inputs["plan"]["requests"])):
        raise ValueError("invalid_late_label_summary")
    for w in receipts:
        reader.file(w["receipt"])
    return dict(through=baseline["through"], month=baseline["month"], published_at=obj["published_at"],
                parent=inputs["baseline"], **{k: totals[k] for k in ("rows", "added", "valid", "missing", "isolated")})


def summarize(reader, key, ref):
    if key in collection_receipts.LOCATIONS:
        return collection_receipts.summarize(reader, key, ref)
    obj = reader.json(ref)
    if key == "late":
        inputs, version = obj["audit"]["inputs"], obj["audit"]["version"]
    elif key == "labels":
        audit = obj["audit"]
        inputs = {k: audit[k] for k in ("kind", "through", "month", "inputs")}
        version = audit["version"]
    else:
        inputs, version = obj["inputs"], obj["version"]
    if ref != as_ref(key, version, ref["sha256"]) or fingerprint(inputs) != version:
        raise ValueError("collection_evidence_version_mismatch")
    handlers = {"post": _post, "traded": _traded, "labels": _labels, "late": _late, "resolution": _resolution}
    if key in {"matched", "dayreview", "bounds"}:
        handler = getattr(collection_checks, key)
        item = handler(reader, obj, reader.file(ref).parent)
    else:
        item = handlers[key](reader, obj)
    return item | dict(version=version)


def _board_snapshot(settings):
    """Expensive reconciliation only during explicit publication, never on a page load."""
    latest = ths_history.latest(settings)
    if not latest or latest["status"] not in {"checkpoint", "processed", "published_with_gaps"}:
        raise ValueError("history_receipt_not_final")
    before = ths_index_store._refs(settings)
    result = ths_history.plan(settings)
    if (not result["admission"]["ready"] or not result["progress"] or not before
            or latest["day"] != result["day"] or result["latest"] != latest
            or ths_history.latest(settings) != latest or ths_index_store._refs(settings) != before):
        raise ValueError("board_snapshot_changed_or_not_ready")
    return dict(through=latest["day"], receipt=latest["receipt"], catalogue=fingerprint(before),
                progress=result["progress"])


def _current(settings):
    path = settings.reports / KIND / "current.json"
    if not path.is_file():
        return None
    ref = json.loads(path.read_bytes())
    record = PublicationReader(settings).json(ref)
    if (record["kind"] != KIND or record["research_ready"] is not False
            or record["preopen_eligible"] is not False
            or record["version"] != fingerprint(record["inputs"])
            or ref["path"] != f"reports/{KIND}/releases/{ref['sha256']}.json"):
        raise ValueError("invalid_collection_evidence_release")
    return record | dict(manifest=ref)


def status(settings):
    record = _current(settings)
    if not record:
        return None
    return dict(version=record["version"], published_at=record["published_at"],
                items=record["inputs"]["items"], boards=record["inputs"].get("boards"),
                manifest=record["manifest"])


def _check_links(items, refs):
    for child, parent in (("matched", "intraday"), ("dayreview", "intraday"), ("bounds", "matched"),
                          ("boundary", "intraday"), ("units", "terminal"), ("extremes", "bounds")):
        if child in items and (parent not in refs or items[child]["parent"] != refs[parent]):
            raise ValueError("collection_check_parent_mismatch")
    if "bounds" in items:
        bounds, matched = items["bounds"], items["matched"]
        if (bounds["supplement"]["total"] != matched["rows"]
                or bounds["supplement"]["active"] != matched["active"]
                or bounds["through"] != matched["through"]):
            raise ValueError("collection_bounds_population_mismatch")
    if "extremes" in items:
        review = items["extremes"]
        if ("bounds" not in items or review["cases"] != items["bounds"]["distances"]["plain"]["million_yuan"]
                or not items["bounds"]["start"] <= review["through"] <= items["bounds"]["through"]):
            raise ValueError("collection_extremes_population_mismatch")
    if "units" in items:
        units = items["units"]
        if ("bounds" not in items or units["source_hash"] != items["bounds"]["source_hash"]
                or units["security_days"] != items["bounds"]["plain"]["sessions_unknown"]
                or not items["bounds"]["start"] <= units["through"] <= items["bounds"]["through"]):
            raise ValueError("collection_units_population_mismatch")


def publish(settings, pins, *, boards=False):
    root = settings.reports / KIND
    if not pins and not boards:
        raise ValueError("missing_collection_evidence")
    with exclusive_file_lock(root / "publish.lock"):
        previous = _current(settings)
        prior = previous["inputs"] if previous else {}
        reader = PublicationReader(settings)
        refs = prior.get("refs", {}) | pins
        items = {k: summarize(reader, k, v) for k, v in refs.items()}
        if "resolution" in items and items["resolution"]["parent"] != refs.get("traded"):
            raise ValueError("minute_resolution_parent_mismatch")
        for child in ("intraday", "terminal"):
            if child in items and items[child]["parent"] != refs.get("resolution"):
                raise ValueError("unmatched_dependent_evidence")
        _check_links(items, refs)
        if "late" in items and items["late"]["parent"] != refs.get("labels"):
            raise ValueError("late_label_parent_mismatch")
        snapshot = _board_snapshot(settings) if boards else prior.get("boards")
        for key, old in prior.get("items", {}).items():
            if items[key]["through"] < old["through"]:
                raise ValueError("collection_evidence_regression")
        if prior.get("boards") and (not snapshot or snapshot["through"] < prior["boards"]["through"]):
            raise ValueError("board_evidence_regression")
        inputs = dict(refs=refs, items=items, boards=snapshot, producer=sha256(Path(__file__)),
                      receipts_producer=sha256(collection_receipts.__file__),
                      checks_producer=sha256(collection_checks.__file__))
        version = fingerprint(inputs)
        if previous and previous["version"] == version:
            return status(settings)
        record = dict(kind=KIND, version=version, published_at=utc_now(), inputs=inputs,
                      previous=previous["manifest"] if previous else None, research_ready=False,
                      preopen_eligible=False)
        ref = write_object(settings, root / "releases", record)
        if reader.json(ref) != record:
            raise ValueError("collection_evidence_readback_mismatch")
        reader.confirm_unchanged()
        update_pointer(root / "current.json", ref)
        return status(settings)
