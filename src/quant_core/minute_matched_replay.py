"""Replay the closed historical comparison and prove absence or presence on the ordinary table."""

from datetime import datetime

from . import minute_intraday as compare, minute_intraday_run as run, minute_intraday_store as store
from . import minute_conflicts
from .infra.artifacts import utc_now
from .infra.hashing import fingerprint
from .infra.publication import PublicationReader

VERSION = "35c17141940228a370bec7e2ba0a1e6e1db9c5bdd02da917d464bce4ce8fed91"
MANIFEST = "d0624346ab69a856ec169f752b3f5300bd08b82a9ff4137072a73e2f8e8ceb81"
RECEIPT = "247645a8210be75b5417a73a41c269f794ac518931cfd22f778412054ab7e87f"
SCOPE = dict(prior=133, new=1223, days=292, affected=1372, outside=16)
MATCH = "same_label_daily_reconciled"
stamp = minute_conflicts._published_at


def _run(settings, data):
    path = store._root(settings, f"runs/{VERSION}/{RECEIPT}.json")
    ref = dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=RECEIPT)
    report = data["reader"].json(ref)
    if (
        report["contract"] != compare.CONTRACT
        or report["source"] != data["manifest"]
        or report["source_version"] != VERSION
        or report["registered_scope"] != data["scope"]
        or report["rules"] != run._rules()
        or report["research_ready"] is not False
        or report["replaces_minutes"] is not False
        or report["status"] != "processed"
        or report["remaining"] != []
        or report["remaining_days"] != 0
        or report["complete"] is not True
        or report["blocked_by"]
        or report["unconfirmed"]
        or report["actual"]["unknown_billing_calls"]
        or report["actual"]["upper_bound_exceeded"]
        or stamp(report["finished_at"]) > stamp(utc_now())
        or store.summary(report["links"]) != report["summary"]
    ):
        raise ValueError("invalid_matched_run")
    summary = report["summary"]
    counts = dict(
        prior=summary["prior"]["securities"],
        new=summary["new"]["securities"],
        days=len(data["tasks"]),
        affected=data["scope"]["affected"],
        outside=data["scope"]["historical_gap"],
    )
    if counts != SCOPE or len(data["active"]) != counts["prior"] + counts["new"]:
        raise ValueError("wrong_matched_scope")
    return ref, report


def _existing(db, reader, manifest, pairs):
    """Restrict old table scans to these days, keys and identity columns. Check aliases both ways."""
    codes, ids = list(pairs), [item["security_id"] for item in pairs.values()]
    if not all(ids) or len(set(ids)) != len(ids):
        raise ValueError("ambiguous_matched_identity")
    day = manifest["trade_date"]
    if fingerprint(manifest["inputs"]) != manifest["version"]:
        raise ValueError("wrong_matched_partition")
    paths = {k: str(reader.file(manifest["files"][k])) for k in ("plain", "coverage")}
    query = """from read_parquet(?,hive_partitioning=false)
               where (stock_code=any(?) or security_id=any(?))"""
    coverage = db.execute(
        """select stock_code,security_id,status,version,trade_date::varchar,frequency """
        + query
        + " and adjustment='plain'",
        [paths["coverage"], codes, ids],
    ).fetchall()
    if len(coverage) != len(pairs) or {r[0] for r in coverage} != set(codes):
        raise ValueError("missing_or_duplicate_matched_coverage")
    old_codes = set(manifest["inputs"].get("opening_review", {}).get("codes", []))
    for code, identity, status, version, trade_date, interval in coverage:
        item = pairs[code]
        expected = "accepted" if item["previous_review"] else "daily_price_difference"
        if (
            identity != item["security_id"]
            or status != expected
            or version != manifest["version"]
            or trade_date != day
            or interval != "1m"
            or (code in old_codes) != item["previous_review"]
        ):
            raise ValueError("changed_matched_coverage")
    rows = db.execute(
        """select stock_code,security_id,count(*),count(distinct bar_time),
                countif((trade_date=? and version=? and adjustment='plain' and frequency='1m') is not true) """
        + query
        + " group by stock_code,security_id",
        [day, manifest["version"], paths["plain"], codes, ids],
    ).fetchall()
    expected = [(c, pairs[c]["security_id"], 240, 240, 0) for c in codes if pairs[c]["previous_review"]]
    if sorted(rows) != sorted(expected):
        raise ValueError("unexpected_existing_ordinary_rows")
    return {code for code, *_ in rows}


def _observations(reader, item, proof, link, raw, finished):
    day = item["day"]
    source = reader.json(proof["panda_receipt"])
    if (
        raw["receipt"] != proof["panda_receipt"]
        or source["observed_at"] != raw["observed_at"]
        or source["data"] != raw["data"]
    ):
        raise ValueError("wrong_matched_raw_binding")
    stamps = dict(
        panda_observed_at=source["observed_at"], ifind_observed_at=reader.json(link["receipt"])["observed_at"]
    )
    refs = dict(
        panda_receipt=proof["panda_receipt"],
        panda_data=source["data"],
        panda_wire=source["wire"],
        ifind_receipt=link["receipt"],
        comparison=link["evidence"],
        conflict=item["conflict_day"],
    )
    for name, ref in item["independent_receipts"].items():
        stamps[name + "_observed_at"] = reader.json(ref)["observed_at"]
        refs[name] = ref
    close = datetime.fromisoformat(day + "T15:00:00+08:00")
    if not all(close <= stamp(t) <= finished for t in stamps.values()):
        raise ValueError("invalid_matched_observation_time")
    return stamps | {name + "_" + k: ref[k] for name, ref in refs.items() for k in ("path", "sha256")}


def _ordinary(db, reader, raw, code):
    path = reader.file(raw["data"])
    frame = db.execute(
        """select symbol,date,minute,datetime,open,high,low,close,volume,amount,num_trades
           from read_parquet(?,hive_partitioning=false) where symbol=? order by datetime""",
        [str(path), code],
    ).df()
    return frame


def replay(settings, db, data, report, old):
    """Use the same evaluator as Q029 verify. Only reread selected symbols for the derived table."""
    reader = data["reader"]
    prior = {fingerprint(t): (t, r) for t, r in data["prior"]}
    tasks = {fingerprint(t): t for t in data["tasks"]}
    original = {
        (r["trade_date"], r["stock_code"]): r["adjustments"]["plain"] for r in data["source"]["items"]
    }
    seen = set()
    finished = stamp(report["finished_at"])
    for link in report["links"]:
        key, previous = link["batch"], link["prior"]
        if type(previous) is not bool or key not in (prior if previous else tasks):
            raise ValueError("duplicate_or_unregistered_matched_batch")
        if previous:
            task, ref = prior.pop(key)
        else:
            task = tasks.pop(key)
            ref = store.cached(settings, task)
        if (
            not ref
            or ref != link["receipt"]
            or store.evaluate(settings, db, data, task, ref, report["rules"], prior=previous, verify=link)
            != link
        ):
            raise ValueError("invalid_matched_replay")
        day = task["day"]
        source = data["days"][day]["source"]
        manifest = reader.json(source)
        if manifest["trade_date"] != day or stamp(manifest["published_at"]) > finished:
            raise ValueError("invalid_matched_publication")
        pairs = {c: data["active"][day, c][0] for c in task["codes"]}
        existing = _existing(db, old, manifest, pairs)
        proof = reader.json(link["evidence"])
        if proof["research_ready"] is not False:
            raise ValueError("invalid_matched_permissions")
        for row in proof["rows"]:
            code = row["stock_code"]
            item = pairs[code]
            side = original[day, code]
            if (
                (day, code) in seen
                or row["prior_review"] is not previous
                or item["previous_review"] is not previous
                or side["status"] != ("accepted" if previous else "daily_price_difference")
                or row["research_ready"] is not False
                or row["original_status_unchanged"] is not True
            ):
                raise ValueError("wrong_matched_key_or_policy")
            seen.add((day, code))
            raw = side["source"]
            refs = _observations(reader, item, row, link, raw, finished)
            refs.update(
                partition_path=source["path"],
                partition_sha256=source["sha256"],
                partition_published_at=manifest["published_at"],
                existing=code in existing,
                original_status=side["status"],
                leading_empty_minutes=side["leading_empty_minutes"],
            )
            frame = None
            if not previous and row["status"] == MATCH:
                frame = _ordinary(db, reader, raw, code)
            yield item, row, refs, frame
    if prior or tasks or seen != set(data["active"]):
        raise ValueError("incomplete_matched_replay")


def load(settings):
    data = store.load(settings, VERSION, MANIFEST)
    ref, report = _run(settings, data)
    old = PublicationReader(settings)

    def confirm():
        store.confirm(settings, data)
        for ref in old.inputs.values():
            old.file(ref)

    return data, ref, report, old, confirm
