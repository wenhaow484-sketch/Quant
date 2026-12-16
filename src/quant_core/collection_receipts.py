"""Validate compact monitoring rows on explicit publication. No live requests or workflow execution."""
from collections import Counter
import re

from .infra.hashing import fingerprint

LOCATIONS = {
    "intraday": "reports/stock_minute_v1/intraday_v1/runs/{parent}",
    "terminal": "reports/stock_minute_v1/close_witness_v1/releases",
    "archive": "reports/premarket_observations_v1/releases",
    "indexcheck": "reports/ths_price_review_v1/runs",
    "notices": "reports/notice_evidence_v1/runs",
    "units": "reports/stock_minute_v1/unit_review_v1/runs",
    "extremes": "reports/stock_minute_v1/large_gaps_v1/runs",
    "capacity": "reports/premarket_capacity_v1/releases",
    "boundary": "reports/stock_minute_v1/minute_boundary_followup_v1/runs",
}


def reference(role, digest, *, parent=None):
    if role not in LOCATIONS or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("invalid_monitoring_receipt")
    if role != "intraday" and parent is not None:
        raise ValueError("unexpected_monitoring_parent")
    if role == "intraday" and (not isinstance(parent, str) or not re.fullmatch("[0-9a-f]{64}", parent)):
        raise ValueError("missing_monitoring_parent")
    folder = LOCATIONS[role].format(parent=parent)
    return dict(path=f"{folder}/{digest}.json", sha256=digest)


def _intraday(reader, obj):
    from . import minute_intraday_store as store

    parent = reader.json(obj["source"])
    if (obj["contract"] != "minute-intraday-v1" or obj["research_ready"] is not False
            or obj["replaces_minutes"] is not False or obj["complete"] is not True or obj["remaining_days"]
            or obj["remaining"] or obj["unconfirmed"] or obj["status"] != "processed"
            or obj["source_version"] != parent["version"] or obj["registered_scope"] != parent["summary"]
            or obj["summary"] != store.summary(obj["links"])):
        raise ValueError("invalid_monitoring_intraday")
    keys = set()
    for link in obj["links"]:
        proof = reader.json(link["evidence"])
        original = reader.file(link["receipt"])
        check = proof.pop("payload_sha256")
        inputs, rows = proof["inputs"], proof["rows"]
        if (check != fingerprint(proof) or fingerprint(inputs) != proof["version"]
                or fingerprint(inputs["request"]) != link["batch"] or inputs["resolution"] != obj["source"]
                or inputs["prior"] != link["prior"] or inputs["high_frequency"] != link["receipt"]
                or proof["research_ready"] is not False or not original.is_file()
                or store.statistics(rows) != link["counts"]):
            raise ValueError("invalid_monitoring_intraday_evidence")
        for row in rows:
            key = (row["day"], row["stock_code"])
            if key in keys or row["day"] != link["day"] or row["research_ready"] is not False:
                raise ValueError("duplicate_or_invalid_minute")
            keys.add(key)
    expected = reader.json(parent["evidence"])["rows"]
    if keys != {(r["day"], r["stock_code"]) for r in expected if r["category"] != "other_gap"}:
        raise ValueError("monitoring_minute_missing")
    combined = Counter(obj["summary"]["prior"]) + Counter(obj["summary"]["new"])
    return dict(parent=obj["source"], through=parent["through"], rows=len(keys),
                matching=combined["matching_sessions"], disputed=combined["disputed"],
                close=combined["close_quarantined"], new_match=obj["summary"]["new"]["matching_sessions"])


def _terminal(reader, obj):
    from . import minute_close_witness as witness

    pilot = reader.json(obj["verification"]["receipt"])
    if (obj["contract"] != witness.CONTRACT or obj["policy"] != witness.POLICY
            or any(obj[k] is not v for k, v in witness.EXCLUSIONS.items())
            or obj["verification"]["status"] != "verified" or obj["source"] != pilot["source"]
            or obj["summary"] != witness.summarize(obj["rows"])
            or obj["summary"]["security_days"] != pilot["summary"]["new"]["close_quarantined"]
            or any(r["status"] != "isolated" for r in obj["rows"])):
        raise ValueError("invalid_monitoring_terminal")
    summary = obj["summary"]
    return dict(parent=obj["source"], through=max(summary["by_day"]), rows=summary["security_days"],
                exact=summary["matched"].get("amount_exact", 0), isolated=summary["isolated"],
                shares=summary["matched"].get("shares", 0), other_minutes=summary["other_minutes"])


def _archive(reader, obj):
    from . import premarket_observations as obs

    summary, days = obj["summary"], obj["days"]
    if (obj["kind"] != obs.KIND or obj["protocol"] != obs.PROTOCOL or summary["admitted"] is not False
            or obj["archive"] != obs.archive.ARCHIVE or summary["signals"] != len(days)
            or summary["phases"] != dict(Counter(r["phase"] for r in days))
            or summary["timely"] != sum(d["timely"] for d in days)
            or summary["rows"] != sum(d["rows"] for d in days)
            or summary["ranked"] != sum(d["ranked"] for d in days)
            or summary["groups"] != {k: obs._counts(days, k) for k in ("primary", "reserve")}):
        raise ValueError("invalid_monitoring_observations")
    reader.file(obj["archive"])
    reader.file(obj["daily"])
    for day in days:
        reader.file(day["all_candidates"])
    return dict(through=max(d["day"] for d in days), checked_on=obj["checked_on"], **summary)


def _indexcheck(reader, obj):
    from . import ths_price_review as review

    if (obj["kind"] != review.KIND or obj["research_ready"] is not False
            or obj["replaces_partition"] is not False or obj["day"] not in review.DAYS
            or obj["index_code"] != review.CODE or reader.json(obj["marker"])["request"] != review.query(obj["day"])
            or obj["decision"] != review._result(obj["day"], obj["original"]["values"], reader.json(obj["reply"]))):
        raise ValueError("invalid_monitoring_prices")
    return dict(through=obj["day"], code=obj["index_code"], state=obj["decision"]["status"])


def summarize(reader, key, ref):
    report = reader.json(ref)
    parent = report.get("source_version") if key == "intraday" else None
    if ref != reference(key, ref["sha256"], parent=parent):
        raise ValueError("unexpected_monitoring_path")
    if key in {"notices", "boundary", "capacity", "units", "extremes"}:
        from .collection_checks import boundary, capacity, extremes, notices, units

        check = {"notices": notices, "boundary": boundary, "capacity": capacity, "units": units,
                 "extremes": extremes}[key]
        return check(reader, report, ref) | dict(version=ref["sha256"])
    handler = {"intraday": _intraday, "terminal": _terminal, "archive": _archive, "indexcheck": _indexcheck}[key]
    return handler(reader, report) | dict(version=ref["sha256"])
