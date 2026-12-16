"""Read only immutable parent receipts. Do not select cases through a current publication pointer."""

from pathlib import Path

from . import minute_boundary as review, minute_intraday as minute, minute_intraday_run as intraday_run
from . import minute_intraday_store as intraday, minute_snapshot_review as snapshot
from . import minute_snapshot_review_store as evidence
from .config import within_root
from .infra.database import memory_database
from .infra.hashing import fingerprint, sha256
from .infra.publication import PublicationReader

EXCLUDED = frozenset((snapshot.OPEN, snapshot.FULL, snapshot.BOUNDARY))


def folder(settings, suffix):
    return within_root(settings.reports, intraday.KIND + "/" + review.KIND + "/" + suffix)


def request_dir(settings, task):
    return folder(settings, "requests/" + task["day"] + "/" + task["code"])


def rules():
    return {Path(p).name: sha256(p) for p in (__file__, Path(__file__).with_name("minute_boundary_run.py"),
                                             review.__file__, snapshot.__file__)}


def _reproduce(reader, db, link, row, item, task):
    day, code = row["day"], row["stock_code"]
    if (row["category"] != "leading_empty_quotes" or row["prior_review"] or row["close_review"]
            or row["conflict_day"] != item["conflict_day"] or row["security_id"] != item["security_id"]
            or not item["two_daily_sources_equal"] or item["plain_trades"] != item["ifind_daily_trades"]
            or item["frozen_ohlc"] != item["diagnostic_traded_ohlc"]):
        raise ValueError("incorrect_boundary_source")
    conflict = reader.json(row["conflict_day"])
    ref = conflict["inputs"]["source"]
    manifest = reader.json(ref)
    if manifest["trade_date"] != day or conflict["inputs"]["day"] != day:
        raise ValueError("mismatched_original_day")
    raw, frame = intraday.minute_opening.raw_stocks(db, reader, manifest, "plain", [code])[code]
    external = minute.tables(reader.json(link["receipt"]), task)[code]
    auction = intraday._auctions(db, reader, link["auction"], day, [code]).get(code, dict(status="unavailable"))
    recalculated = minute.compare(item, frame, external, auction) | dict(
        panda_receipt=raw, post_receipt=None, conflict_day=item["conflict_day"])
    if fingerprint(recalculated) != fingerprint(row):
        raise ValueError("intraday_dispute_replay_mismatch")
    for original in item["independent_receipts"].values():
        reader.file(original)
    minutes = snapshot.minutes(day, frame, external)
    spans = review.episodes(minutes)
    if (any(s["last"] != s["first"] + 1 for s in spans) or len(spans) * 2 != row["volume_differences"]
            or sum(z["panda"]["num_trades"] for z in minutes) != item["ifind_daily_trades"]
            or minutes[-1]["panda_total"]["volume"] != item["ifind_quote"]["volume"]):
        raise ValueError("non_adjacent_or_incomplete_boundary")
    return dict(minutes=minutes, episodes=spans, daily=item["ifind_quote"],
                sources=dict(ordinary=raw, minute_manifest=ref, high_frequency=link["receipt"],
                             comparison=link["evidence"], daily=item["independent_receipts"],
                             conflict_day=item["conflict_day"], security_id=item["security_id"]))


def _parent(settings, reader):
    path = intraday._root(settings, f"runs/{evidence.VERSION}/{evidence.PARENT}.json")
    ref = dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=evidence.PARENT)
    report = reader.json(ref)
    if (report["complete"] is not True or report["remaining"] or report["unconfirmed"]
            or report["source_version"] != evidence.VERSION or report["source"]["sha256"] != evidence.MANIFEST
            or report["rules"] != intraday_run._rules() or report["summary"] != intraday.summary(report["links"])
            or report["summary"]["new"]["disputed"] != 24 or report["research_ready"] is not False
            or report["replaces_minutes"] is not False):
        raise ValueError("changed_intraday_report")
    doc = reader.json(report["source"])
    if doc["version"] != evidence.VERSION or doc["research_ready"] is not False:
        raise ValueError("changed_daily_parent")
    mapping = {(x["day"], x["stock_code"]): x for x in reader.json(doc["evidence"])["rows"]}
    return ref, report, mapping


def source(settings):
    reader = PublicationReader(settings)
    ref, report, items = _parent(settings, reader)
    cases = {}
    with memory_database() as db:
        for link in report["links"]:
            if link["prior"] or not link["counts"].get("disputed") or link["day"] in {d for d, _ in EXCLUDED}:
                continue
            proof = reader.json(link["evidence"])
            digest = proof.pop("payload_sha256")
            inputs = proof["inputs"]
            task = inputs["request"]
            if (fingerprint(proof) != digest or fingerprint(inputs) != proof["version"]
                    or inputs["resolution"] != report["source"] or inputs["high_frequency"] != link["receipt"]
                    or inputs["rules"] != report["rules"] or inputs["prior"] or inputs["auction"] != link["auction"]
                    or task != minute.task(link["day"], task["codes"]) or fingerprint(task) != link["batch"]):
                raise ValueError("unbound_intraday_receipt")
            for row in proof["rows"]:
                if row["status"] != "disputed":
                    continue
                key = row["day"], row["stock_code"]
                if key in EXCLUDED or key in cases or key[0] != link["day"]:
                    raise ValueError("duplicate_or_excluded_boundary")
                cases[key] = _reproduce(reader, db, link, row, items[key], task)
    tasks = [review.request(key, case) for key, case in cases.items()]
    tasks.sort(key=lambda t: ((t["day"], t["code"]) != review.PILOT, t["upper"], t["day"], t["code"]))
    totals = review.describe(tasks)
    if (review.PILOT not in cases or len(tasks) != 21 or totals["episodes"] != 53
            or totals["market_cells"] > review.MAX_CELLS):
        raise ValueError("unexpected_boundary_scope_or_budget")
    reader.confirm_unchanged()
    return dict(source=ref, tasks=tasks, cases=cases)


def duplicate(settings, task):
    if evidence.previous(settings, task):
        return True
    previous = evidence.folder(settings, "requests/" + task["day"])
    return any(previous.glob(task["code"] + "-*"))
