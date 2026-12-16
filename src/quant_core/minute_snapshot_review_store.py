"""Bind each snapshot to the completed intraday audit and re-read both original minute sources."""

import json
from pathlib import Path

from . import minute_intraday as minute, minute_intraday_run as run, minute_intraday_store as store
from . import minute_snapshot_review as review
from .config import within_root
from .infra.database import memory_database
from .infra.hashing import fingerprint, sha256

VERSION = "35c17141940228a370bec7e2ba0a1e6e1db9c5bdd02da917d464bce4ce8fed91"
MANIFEST = "d0624346ab69a856ec169f752b3f5300bd08b82a9ff4137072a73e2f8e8ceb81"
PARENT = "247645a8210be75b5417a73a41c269f794ac518931cfd22f778412054ab7e87f"


def folder(settings, suffix):
    return within_root(settings.reports, store.KIND + "/" + review.KIND + "/" + suffix)


def request_folder(settings, request):
    # Only six fields are permitted. Keep two full content digests out of the same Windows path.
    if request != review.task(request["position"]):
        raise ValueError("unknown_snapshot_request")
    times = [request["query"][k][-8:].replace(":", "") for k in ("starttime", "endtime")]
    return folder(settings, "requests/" + request["day"] + "/" + "-".join([request["code"], *times]))


# The first disputed bar is pinned as a single observation, never stored as a quote in source.
OPENING_DIGEST = "885b162787e07bf312b02492d0b3368442cb87b461a3f6d2cb9fcbf63181e796"


def opening_matches(row):
    p, q = row["panda"], row["ifind"]
    count, shares = p["num_trades"], p["volume"]
    if (not all(minute._number(v) and v == int(v) for v in (count, shares))
            or not shares == q["volume"] == row["panda_total"]["volume"] == row["ifind_total"]["volume"]):
        return False
    prices = [[minute._cents(side[k]) for k in minute.PRICE] for side in (p, q)]
    return fingerprint([*prices, int(count), int(shares), row["panda_total"]["amount_cents"],
                        row["ifind_total"]["amount_cents"]]) == OPENING_DIGEST


def _validate(key, case, rows):
    differences = [r["time"][11:16] for r in rows if r["panda"]["volume"] != r["ifind"]["volume"]]
    first = next(r for r in rows if r["panda"]["volume"] or r["ifind"]["volume"])
    if key == review.OPEN:
        ok = (not differences and first["time"].endswith("09:37:00") and case["traded_price_differences"] == 1
              and first["panda"]["open"] != first["ifind"]["open"]
              and opening_matches(first))
    elif key == review.FULL:
        ok = (not differences and case["traded_price_differences"] == 0 and case["amount_basis"] == "different"
              and case["amount_differences"] == 75)
    else:
        expected = [label for window in review.WINDOWS if window[0] == key for label in window[3]]
        ok = differences == expected and all(
            r["panda_total"] == r["ifind_total"] for r in rows if r["time"][11:16] in expected[1::2])
    if not ok:
        raise ValueError("changed_dispute_scope")


def _cases(settings, db, data, link, task, approved):
    reader = data["reader"]
    day = link["day"]
    if (link["receipt"] != store.cached(settings, task)
            or store.evaluate(settings, db, data, task, link["receipt"], run._rules(), verify=link) != link):
        raise ValueError("intraday_evidence_did_not_reproduce")
    codes = [c for d, c in approved if d == day]
    bars = store.minute_opening.raw_stocks(db, reader, reader.json(data["days"][day]["source"]), "plain", codes)
    external = minute.tables(reader.json(link["receipt"]), task)
    result = {}
    for row in reader.json(link["evidence"])["rows"]:
        key = day, row["stock_code"]
        if key not in approved:
            continue
        item, expected = data["active"][key]
        raw, frame = bars[key[1]]
        if (row["status"] != "disputed" or row["panda_receipt"] != expected or expected != raw
                or item["frozen_ohlc"] != item["diagnostic_traded_ohlc"]
                or item["ifind_daily_trades"] != item["plain_trades"] or not item["two_daily_sources_equal"]):
            raise ValueError("changed_dispute_source")
        rows = review.minutes(day, frame, external[key[1]])
        _validate(key, row, rows)
        sources = dict(ordinary=raw, high_frequency=link["receipt"], comparison=link["evidence"],
                       daily=item["independent_receipts"], conflict_day=item["conflict_day"],
                       security_id=item["security_id"], daily_count=item["ifind_daily_trades"])
        result[key] = dict(minutes=rows, daily=item["ifind_quote"], sources=sources)
    return result


def source(settings):
    data = store.load(settings, VERSION, MANIFEST)
    reader = data["reader"]
    path = store._root(settings, f"runs/{VERSION}/{PARENT}.json")
    ref = dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=PARENT)
    report = reader.json(ref)
    if (report["complete"] is not True or report["remaining"] or report["unconfirmed"]
            or report["source"] != data["manifest"] or report["source_version"] != VERSION
            or report["rules"] != run._rules() or report["summary"] != store.summary(report["links"])
            or report["summary"]["new"]["disputed"] != 24 or report["research_ready"] is not False
            or report["replaces_minutes"] is not False):
        raise ValueError("unbound_or_incomplete_intraday_run")
    tasks = {fingerprint(task): task for task in data["tasks"]}
    approved = {spec[0] for spec in review.WINDOWS}
    cases, disputes = {}, set()
    with memory_database() as db:
        for link in report["links"]:
            if link["prior"]:
                continue
            task = tasks.pop(link["batch"])
            if link["counts"].get("disputed"):
                proof = reader.json(link["evidence"])
                disputes.update((r["day"], r["stock_code"]) for r in proof["rows"] if r["status"] == "disputed")
                if link["day"] in {d for d, _ in approved}:
                    cases.update(_cases(settings, db, data, link, task, approved))
    if tasks or len(disputes) != 24 or set(cases) != approved or not approved <= disputes:
        raise ValueError("incomplete_snapshot_scope")
    store.confirm(settings, data)
    return dict(parent=ref, cases=cases, deferred=sorted(disputes - approved))


def rules():
    runner = Path(__file__).with_name("minute_snapshot_review_run.py")
    return {Path(f).name: sha256(f) for f in (__file__, review.__file__, runner)}


def previous(settings, request):
    # Avoid duplicate billing even if a matching original snapshot exists outside this new report series.
    historical = within_root(settings.raw, "ifind/opening_disputes/" + request["day"])
    if (historical / (fingerprint(request["query"]) + ".json")).exists():
        return True
    for path in historical.glob("receipts/*.json"):
        raw = json.loads(path.read_bytes())
        if raw["endpoint"] != review.ENDPOINT:
            continue
        query = raw["query"]
        if (request["code"] in query["codes"].split(",") and query["indicators"] == request["query"]["indicators"]
                and query["starttime"] <= request["query"]["starttime"]
                and query["endtime"] >= request["query"]["endtime"]):
            return True
    return False
