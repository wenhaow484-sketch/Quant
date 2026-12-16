"""Frozen input bindings, local iFinD receipts and independent, immutable per-batch comparisons."""

from collections import Counter, defaultdict
import json
import re

from . import minute_crosscheck as cross, minute_crosscheck_run as controls
from . import minute_intraday as compare, minute_opening, minute_resolution as resolution, opening_auction
from .config import within_root
from .infra.artifacts import json_new, file_reference
from .infra.database import memory_database
from .infra.hashing import fingerprint, sha256
from .infra.publication import PublicationReader
from .minute_source import KIND

FOLDER = KIND + "/intraday_v1"


def _root(settings, sub):
    return within_root(settings.reports, FOLDER + "/" + sub)


def load(settings, version, manifest_sha256):
    if not all(re.fullmatch("[a-f0-9]{64}", s) for s in (version, manifest_sha256)):
        raise ValueError("invalid_resolution_reference")
    folder = within_root(settings.reports, f"{KIND}/resolution_v1/{version}")
    ref = dict(path=(folder / "manifest.json").relative_to(settings.warehouse).as_posix(), sha256=manifest_sha256)
    reader = PublicationReader(settings)
    document = reader.json(ref)
    inputs = document["inputs"]
    if (not version == document["version"] == fingerprint(inputs) or inputs["contract"] != resolution.CONTRACT
            or inputs["producer_sha256"] != sha256(resolution.__file__)
            or document["complete_external_evidence"] is not True or document["research_ready"] is not False
            or document["replaces_minutes"] is not False or reader.file(document["evidence"]).parent != folder / "evidence"):
        raise ValueError("invalid_intraday_source")
    payload = reader.json(document["evidence"])
    source = cross.load_source(settings, document["source_version"], inputs["traded_manifest"]["sha256"])
    bound, pinned, closed = resolution._bound_receipt(settings, source, inputs["crosscheck_receipt"]["sha256"])
    if (not closed or bound != inputs["crosscheck_receipt"] or source["manifest"] != inputs["traded_manifest"]
            or payload["version"] != version or payload["research_ready"] is not False):
        raise ValueError("incomplete_intraday_source")
    rows = payload["rows"]
    if resolution._summarize(rows, source["scope"]["security_days"]) != document["summary"]:
        raise ValueError("unreconciled_intraday_scope")
    days = {d["day"]: d for d in source["report"]["days"]}
    groups, previous, active, order, post = defaultdict(list), defaultdict(list), {}, {}, {}
    for row, item in zip(rows, source["items"], strict=True):
        day, code = resolution._key(item)
        expected = resolution._classify(item, pinned[day, code], row["integer_proof"]) | dict(
            conflict_day=days[day]["manifest"])
        if fingerprint(expected) != fingerprint(row):
            raise ValueError("changed_resolution_row")
        if row["category"] == "other_gap":
            continue
        active[day, code] = (row, item["adjustments"]["plain"]["source"]["receipt"])
        if row["category"] == "close_difference":
            post[day, code] = item["adjustments"]["post"]["source"]["receipt"]
        if row["previous_review"]:
            previous[day].append(code)
        else:
            groups[day].append(code)
            priority = {"plain_activity_shortfall": 0, "last_trade_differs_from_display": 1}.get(row["level"], 2)
            order[day] = min(order.get(day, 2), priority)
    # A small counterexample first, then the other shortfalls, then other close and opening cases.
    stamps = sorted(groups, key=lambda d: (order[d], len(groups[d]) if order[d] == 0 else 0, d))
    tasks = [compare.task(day, sorted(groups[day])) for day in stamps]
    archived = []
    for day in sorted(previous):
        proof = reader.json(days[day]["manifest"])["evidence"]["opening_review"]
        group = cross.traded._one(reader.json(proof["comparison"])["days"], "day", day)
        archived.append((compare.task(day, sorted(previous[day])), group["receipts"][compare.ENDPOINT]))
    releases = opening_auction.releases(settings, document["start"], document["through"])
    auctions = {d: releases[d]["ref"] for d in days if d in releases}
    return dict(version=version, manifest=ref, reader=reader, source=source, active=active, tasks=tasks,
                prior=archived, days=days, auctions=auctions, scope=document["summary"], post=post)


def confirm(settings, data):
    controls._check_source(settings, data["source"])
    data["reader"].confirm_unchanged()


def request_dir(settings, task):
    return _root(settings, "requests/" + task["day"] + "/" + fingerprint(task))


def cached(settings, task):
    folder = request_dir(settings, task)
    marker, receipt = folder / "attempt.json", folder / "confirmed.json"
    if not marker.exists():
        if receipt.exists() or (folder / "receipts").exists():
            raise ValueError("unbound_intraday_file")
        return None
    if json.loads(marker.read_bytes())["request"] != task:
        raise ValueError("changed_intraday_request")
    if not receipt.is_file():
        return {"uncertain": True}
    ref = json.loads(receipt.read_bytes())
    if within_root(settings.warehouse, ref["path"]) != folder / "receipts" / (ref["sha256"] + ".json"):
        raise ValueError("unbound_intraday_receipt")
    return ref


def _auctions(db, reader, ref, day, codes):
    if not ref:
        return {}
    record = reader.json(ref)
    if record["trade_date"] != day or record["kind"] != opening_auction.KIND:
        raise ValueError("invalid_auction_reference")
    query = opening_auction.with_amount_basis("select * from read_parquet(?,hive_partitioning=false)")
    rows = db.execute(
        f"""select stock_code,security_id,status,auction_volume_shares,auction_amount_cny,amount_basis,source
            from ({query}) where stock_code=any(?) and trade_date=? and version=?""",
        [str(reader.file(record["data"])), codes, day, record["version"]],
    ).fetchall()
    out = {}
    for code, identity, status, volume, amount, basis, source in rows:
        if code in out or source != "iFinD":
            raise ValueError("unexpected_auction_identity")
        if status in ("traded", "no_trade") and volume is not None and amount is not None:
            out[code] = dict(security_id=identity, status=status, shares=int(volume),
                             amount_cny=str(amount), amount_basis=basis)
    return out


def _measure(db, data, task, external, auction):
    day, codes = task["day"], task["codes"]
    reader = data["reader"]
    manifest = reader.json(data["days"][day]["source"])
    batches = minute_opening.raw_stocks(db, reader, manifest, "plain", codes)
    needed = [c for c in codes if data["active"][day, c][0]["category"] == "close_difference"]
    adjusted = minute_opening.raw_stocks(db, reader, manifest, "post", needed) if needed else {}
    opening = _auctions(db, reader, auction, day, codes)
    results = []
    for code in codes:
        item, expected = data["active"][day, code]
        if code not in batches or batches[code][0] != expected:
            raise ValueError("changed_intraday_panda_receipt")
        evidence = opening.get(code, dict(status="unavailable"))
        if evidence.get("security_id", item["security_id"]) != item["security_id"]:
            raise ValueError("changed_auction_security_id")
        post_ref = post = None
        if code in needed:
            post_ref, post = adjusted[code]
            if post_ref != data["post"][day, code]:
                raise ValueError("changed_intraday_post_receipt")
        result = compare.compare(item, batches[code][1], external.get(code), evidence, post=post)
        results.append(result | dict(panda_receipt=expected, post_receipt=post_ref, conflict_day=item["conflict_day"]))
    return results


def evaluate(settings, db, data, task, ref, rules, *, prior=False, write=False, verify=None):
    reader = data["reader"]
    external = compare.tables(reader.json(ref), task)
    auction = data["auctions"].get(task["day"])
    if verify is not None:
        auction = verify["auction"]
    inputs = dict(contract=compare.CONTRACT, resolution=data["manifest"], request=task,
                  high_frequency=ref, prior=prior, auction=auction, rules=rules)
    version = fingerprint(inputs)
    path = _root(settings, f"comparisons/{task['day']}/{version}.json")
    if verify is not None and reader.file(verify["evidence"]) != path:
        raise ValueError("changed_intraday_comparison")
    if path.is_file():
        saved = file_reference(settings, path)
        proof = reader.json(saved)
        digest = proof.pop("payload_sha256")
        if fingerprint(proof) != digest or proof["inputs"] != inputs or proof["version"] != version:
            raise ValueError("invalid_intraday_checkpoint")
        rows = proof["rows"]
        if verify is not None and fingerprint(_measure(db, data, task, external, auction)) != fingerprint(rows):
            raise ValueError("intraday_readback_mismatch")
    else:
        rows = _measure(db, data, task, external, auction)
        saved = None
        if write:
            proof = dict(inputs=inputs, version=version, rows=rows, research_ready=False)
            final = proof | dict(payload_sha256=fingerprint(proof))
            json_new(path, final)
            saved = file_reference(settings, path)
            if reader.json(saved) != final:
                raise ValueError("intraday_proof_readback")
    if [r["stock_code"] for r in rows] != task["codes"] or any(r["day"] != task["day"] for r in rows):
        raise ValueError("incomplete_intraday_checkpoint")
    return dict(day=task["day"], prior=prior, batch=fingerprint(task), auction=auction,
                evidence=saved, receipt=ref, counts=statistics(rows))


def statistics(rows):
    counts = Counter()
    counts["securities"] = len(rows)
    for r in rows:
        counts[r["status"]] += 1
        counts["comparable"] += int(r["comparable"])
        counts["exact_clocks"] += int(r.get("exact_clock", False))
        counts["matching_sessions"] += int(r.get("matched_same_labels", False))
        counts["possible_missing_bars"] += len(r.get("possible_missing_panda_times", []))
        counts["possible_missing_sessions"] += int(bool(r.get("possible_missing_panda_times")))
        counts["different_minutes"] += len(r.get("differences", []))
        counts["close_cases"] += int(r["category"] == "close_difference")
        if r.get("close_review"):
            counts[r["close_review"]["evidence"]] += 1
            counts["offsetting_lunch_differences"] += int(r["close_review"]["offsetting_lunch_differences"])
        if r.get("opening"):
            counts[r["opening"]["state"]] += 1
    return dict(counts)


def summary(links):
    counts = {"prior": Counter(), "new": Counter()}
    for link in links:
        counts["prior" if link["prior"] else "new"].update(link["counts"])
    return {k: dict(v) for k, v in counts.items()}
