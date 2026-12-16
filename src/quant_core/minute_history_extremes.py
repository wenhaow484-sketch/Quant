"""Independent check of the two extreme amount deviations in the first 122 added dates."""

from contextlib import ExitStack
from pathlib import Path
import re

from . import (
    minute_history_review as history,
    minute_large_gaps as previous,
    minute_large_gaps_source as source,
)
from .config import within_root
from .infra.artifacts import utc_now
from .infra.database import memory_database
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader, write_object

PARENT = history._ref("360149cc9fe01d5f131b2580b63eb7a203234db642cd7865fdbc68fe5feb0e32")
FOLDER = history.FOLDER + "/extreme_receipts_v1"
REQUESTS = previous.requests
CASES = (("2024-02-21", "002657.SZ", "13:01:00"), ("2023-12-22", "002555.SZ", "13:01:00"))


def require(value, reason):
    if not value:
        raise ValueError("history_extreme_" + reason)


def _cases(db, reader, parent):
    sources, paths = {}, []
    for day in parent["inputs"]["days"]:
        item = day["amounts"]
        check = reader.json(item["receipt"])
        require(day["day"] == check["source"]["day"] and check["stats"] == item["stats"], "daily_ledger")
        sources[day["day"]] = check["source"]
        paths.append(str(reader.file(check["data"])))
    require(len(paths) == len(sources) == parent["info"]["days"] == 122, "days")
    # 以分为单位，包含恰好达到百万元的两侧差额。先扫描整段冻结台账，再核对范围。
    rows = db.execute(
        """
        select trade_date::varchar,stock_code,bar_time::time::varchar,
               low_fen, high_fen, shares, amount_fen, delta_fen, version
          from read_parquet(?, hive_partitioning=false) where shares>0 and abs(delta_fen)>=?
          order by trade_date desc,stock_code,bar_time
    """,
        [paths, source.MIN_FEN],
    ).fetchall()
    require(tuple(r[:3] for r in rows) == CASES, "unexpected_cases")
    output = []
    for day, code, stamp, lo, hi, shares, gross, gap, version in rows:
        require(version == sources[day]["version"], "version")
        case = dict(time=stamp, low_fen=lo, high_fen=hi, shares=shares, amount_fen=gross, delta_fen=gap)
        output.extend(source._day(reader, db, day, sources[day], {code: case}))
    return output


def _rules():
    return previous._rules() | {Path(__file__).name: sha256(__file__)}


def _data(settings):
    reader = PublicationReader(settings)
    rules = _rules()
    parent = history._load(settings, PARENT)
    require(parent["selection"] == history._scope(settings, parent["info"]["start"])[0], "source_change")
    reader.file(PARENT)
    with memory_database(threads=1, memory_limit="768MB") as db:
        cases = _cases(db, reader, parent)
    batches = [[source.hf.task(day, [code])] for day, code, _ in CASES]
    inputs = dict(
        parent=PARENT,
        rules=rules,
        rows=fingerprint(cases),
        batches=fingerprint(batches),
        contract="history-extremes-v1",
        minimum=source.MIN_FEN,
    )
    return dict(reader=reader, rows=cases, batches=batches, inputs=inputs)


def _check(data):
    data["reader"].confirm_unchanged()
    require(_rules() == data["inputs"]["rules"], "rule_change")


def _brief(ref, record):
    return {k: record[k] for k in ("status", "reason", "summary", "actual")} | dict(receipt=ref)


def run(settings, *, write=False, plan_sha256=None):
    require(
        type(write) is bool
        and write == (plan_sha256 is not None)
        and (not write or (isinstance(plan_sha256, str) and re.fullmatch("[a-f0-9]{64}", plan_sha256))),
        "mode",
    )
    with ExitStack() as stack:
        if write:
            for name in previous.review.LOCKS:
                stack.enter_context(exclusive_file_lock(within_root(settings.state, name)))
        data = _data(settings)
        plan, known = previous._plan(settings, data)
        digest = fingerprint(plan)
        _check(data)
        if not write:
            return dict(
                status="blocked" if plan["blocked_by"] else "planned",
                plan_sha256=digest,
                upper=plan["upper"],
                reason=plan["blocked_by"],
                summary=source.audit(data["rows"], data["batches"], known)["summary"],
            )
        require(plan_sha256 == digest and not plan["blocked_by"], "plan")
        idx = len(plan["links"])
        require(
            0 <= idx <= len(data["batches"]) == 2
            and plan["input_hash"] == fingerprint(data["inputs"])
            and plan["selected"] == (data["batches"][idx] if idx < 2 else [])
            and plan["upper"] == REQUESTS.controls._cost(data["batches"][idx : idx + 1])
            and len(plan["selected"]) <= 1
            and plan["upper"]["business_calls"] <= 1
            and plan["upper"]["market"] <= 1440,
            "batch",
        )
        if not plan["selected"]:
            return dict(
                status="already_collected",
                summary=source.audit(data["rows"], data["batches"], known)["summary"],
            )
        stop, actual = REQUESTS.collect(settings, data, plan)
        links, known, pending, blocked = REQUESTS.inventory(settings, data)
        result = source.audit(data["rows"], data["batches"], known)
        reason = blocked or stop
        if not reason and not previous._meter(plan, links[len(plan["links"]) :], actual):
            reason = "quota_unconfirmed"
        if not reason and (
            not result["rows"][0]["external"]
            or not all(result["rows"][0]["external"][k] for k in ("active", "volume_equal"))
        ):
            reason = "pilot_incomparable"
        status = "blocked" if reason else "checkpoint" if pending else "processed"
        record = dict(
            inputs=data["inputs"],
            plan=plan,
            plan_sha256=digest,
            links=links,
            actual=actual,
            status=status,
            reason=reason,
            finished=utc_now(),
            **result,
            **source.FLAGS,
        )
        _check(data)
        ref = write_object(settings, within_root(settings.reports, FOLDER), record)
        require(data["reader"].json(ref) == record, "readback")
        return _brief(ref, record)


def verify(settings, digest):
    require(isinstance(digest, str) and re.fullmatch("[a-f0-9]{64}", digest), "digest")
    ref = dict(path=f"reports/{FOLDER}/{digest}.json", sha256=digest)
    data = _data(settings)
    reader = data["reader"]
    record = reader.json(ref)
    plan = record["plan"]
    links, known, pending, blocked = REQUESTS.inventory(settings, data, pinned=record["links"])
    result = source.audit(data["rows"], data["batches"], known)
    index = len(plan["links"])
    task = data["batches"][index][0] if index < len(data["batches"]) else None
    require(
        task is not None
        and record["inputs"] == data["inputs"]
        and plan["input_hash"] == fingerprint(record["inputs"])
        and record["plan_sha256"] == fingerprint(plan)
        and not plan["blocked_by"]
        and not blocked
        and not record["reason"]
        and links == record["links"]
        and plan["links"] == links[:index]
        and len(links) == index + 1
        and plan["selected"] == [task]
        and plan["upper"] == REQUESTS.controls._cost([[task]])
        and reader.json(links[index]["attempt"])["plan_sha256"] == record["plan_sha256"]
        and previous._meter(plan, links[index:], record["actual"])
        and record["status"] == ("checkpoint" if pending else "processed")
        and result["rows"][0]["external"]["active"]
        and result["rows"][0]["external"]["volume_equal"]
        and fingerprint(result) == fingerprint({k: record[k] for k in result})
        and all(record[k] == v and type(record[k]) is type(v) for k, v in source.FLAGS.items()),
        "replay",
    )
    _check(data)
    return _brief(ref, record)
