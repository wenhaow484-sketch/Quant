"""Read back the first separate history segment, without changing the data or older releases."""

from datetime import datetime
import re

from . import collection_evidence, collection_receipts, minute_history_extremes as extremes
from .config import within_root
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader, write_object

CONTRACT = "minute-history-evidence-v1"
FOLDER = extremes.history.FOLDER + "/support_v1"
RESOLUTION = collection_evidence.as_ref(
    "resolution",
    "55e572837d689b184ba16afcb7fc863c0658ac95b83934f0707c6645fbf125f0",
    "e8466cd2e749a714ce824975cd783bfa59d520131506a5f1c049a43313b3becb",
)
INTRADAY = collection_receipts.reference(
    "intraday",
    "45153a9b30f16d535fd61c5db10610b846bd8c67cdda2bafddfc790af59ffadf",
    parent="55e572837d689b184ba16afcb7fc863c0658ac95b83934f0707c6645fbf125f0",
)
LARGE = "e28cbada196d35dd2d6a8123aab5fc3be56f9fdaa89119ce95820aaa9d65aa13"
FLAGS = dict(
    historical_only=True,
    research_ready=False,
    executable=False,
    admitted=0,
    replaces_minutes=False,
    shifts_applied=False,
)


def _require(valid, reason):
    if not valid:
        raise ValueError("minute_history_evidence_" + reason)


def _pins():
    return dict(
        contract=CONTRACT,
        history=extremes.PARENT,
        resolution=RESOLUTION,
        intraday=INTRADAY,
        extremes=LARGE,
        implementation=sha256(__file__),
    )


def _link_days(reader, report, conflict):
    days = report["inputs"]["days"]
    members = report["selection"]["members"]
    _require(
        len(conflict["days"]) == len(days) == len(members) == report["info"]["days"]
        and conflict["summary"] == report["inputs"]["summary"]["prices"],
        "range",
    )
    keys = []
    for member, reviewed, original in zip(members, days, conflict["days"], strict=True):
        day = member["day"]
        _require(
            day == original["day"] == reviewed["day"] and member["source"] == original["source"], "source"
        )
        proof = reader.json(reviewed["receipt"])["evidence"]
        _require(proof == reader.json(original["manifest"])["evidence"], "conflict")
        keys.extend((day, r["stock_code"]) for r in proof["rows"])
    _require(len(set(keys)) == len(keys) == conflict["summary"]["affected"], "keys")
    return set(keys)


def _adjacent(rows):
    # Retain discrepancies. A return to the same cumulative share count is not a timestamp correction.
    pairs = []
    for row in rows:
        changes = [d for d in row["differences"] if d["ifind_minus_panda_shares"]]
        _require(row["status"] == "disputed" and changes and len(changes) % 2 == 0, "changes")
        for before, after in zip(changes[::2], changes[1::2], strict=True):
            start, end = [datetime.fromisoformat(d["time"]) for d in (before, after)]
            shares = before["ifind_minus_panda_shares"]
            cents = before["ifind_minus_panda_cents"] + after["ifind_minus_panda_cents"]
            _require(
                start.date().isoformat() == end.date().isoformat() == row["day"]
                and (end - start).total_seconds() == 60
                and shares > 0
                and shares == -after["ifind_minus_panda_shares"],
                "unpaired",
            )
            pairs.append(
                dict(
                    day=row["day"],
                    code=row["stock_code"],
                    first=before["time"],
                    second=after["time"],
                    shares=shares,
                    gap_fen=cents,
                    first_empty=before["panda"]["volume"] == 0,
                )
            )
    return pairs


def _summarize(reader, report, large):
    daily = collection_evidence.summarize(reader, "resolution", RESOLUTION)
    traded = collection_evidence.summarize(reader, "traded", daily["parent"])
    intra = collection_evidence.summarize(reader, "intraday", INTRADAY)
    conflict = reader.json(reader.json(daily["parent"])["inputs"]["conflict_report"])
    keys = _link_days(reader, report, conflict)
    evidence = reader.json(reader.json(RESOLUTION)["evidence"])["rows"]
    run = reader.json(INTRADAY)
    rows = [r for link in run["links"] for r in reader.json(link["evidence"])["rows"]]
    scope = {k: report["info"][k] for k in ("start", "through", "days")}
    _require(
        all(report["info"][k] == daily[k] == traded[k] for k in scope)
        and intra["parent"] == RESOLUTION
        and not run["summary"]["prior"]
        and len(keys) == len(evidence) == len(rows) == daily["affected"] == intra["rows"]
        and all({(r["day"], r["stock_code"]) for r in group} == keys for group in (evidence, rows)),
        "join",
    )
    disputes = [r for r in rows if r["status"] == "disputed"]
    pairs = _adjacent(disputes)
    close = [r for r in rows if r["status"] == "close_quarantined"]
    _require(
        intra["matching"] + len(disputes) + len(close) == len(rows)
        and len(close) == daily["close_quarantined"] == intra["close"]
        and all(r["close_review"]["evidence"] == "both_last_trades_differ_from_display" for r in close)
        and len(disputes) == intra["disputed"]
        and {(p["code"], p["first"]) for p in pairs if p["first_empty"]}
        == {(r["stock_code"], t) for r in disputes for t in r["possible_missing_panda_times"]},
        "counts",
    )
    summary = large["summary"]
    _require(
        large["status"] == "processed"
        and large["receipt"]["sha256"] == LARGE
        and summary["external"]
        == summary["cases"]
        == report["inputs"]["summary"]["distances"]["million_yuan"]
        and all(summary[k] is v for k, v in FLAGS.items() if k != "admitted")
        and summary["admitted"] == 0,
        "extremes",
    )
    totals = dict(
        **scope,
        conflicts=len(rows),
        daily_explained=daily["strict_daily_only"],
        floor=daily["integer_floor"],
        floor_cents=daily["integer_floor_gap_cents"],
        matched=intra["matching"],
        disputed=len(disputes),
        close=len(close),
        adjacent_pairs=len(pairs),
        first_empty=sum(p["first_empty"] for p in pairs),
        shares=sum(p["shares"] for p in pairs),
        max_pair_gap_fen=max((abs(p["gap_fen"]) for p in pairs), default=0),
        extremes=summary["cases"],
        confirmed=summary["million"],
        same_side=summary["same_side"],
    )
    return dict(totals=totals, pairs=pairs, **FLAGS)


def _build(settings):
    pins = _pins()
    reader = PublicationReader(settings)
    report = extremes.history._load(settings, extremes.PARENT)
    _require(reader.json(extremes.PARENT) == report, "parent")
    large = extremes.verify(settings, LARGE)
    result = dict(inputs=pins, **_summarize(reader, report, large))
    _require(_pins() == pins, "changed")
    reader.confirm_unchanged()
    return result


def _ref(digest):
    _require(isinstance(digest, str) and re.fullmatch("[a-f0-9]{64}", digest), "digest")
    return dict(path=f"reports/{FOLDER}/{digest}.json", sha256=digest)


def _brief(obj):
    return dict(version=fingerprint(obj), parent=obj["inputs"]["history"], **obj["totals"], **FLAGS)


def status(settings, digest):
    """Read one explicitly pinned compact report, without network or historical scans."""
    ref = _ref(digest)
    if not within_root(settings.warehouse, ref["path"]).is_file():
        return None
    obj = PublicationReader(settings).json(ref)
    _require(
        obj["inputs"] == _pins() and all(obj[k] == v and type(obj[k]) is type(v) for k, v in FLAGS.items()),
        "status",
    )
    return _brief(obj) | dict(receipt=ref)


def run(settings, *, write=False, version=None, receipt=None):
    _require(
        type(write) is bool and write == (version is not None) and not (write and receipt is not None), "mode"
    )
    if receipt is not None:
        _ref(receipt)
    obj = _build(settings)
    result = _brief(obj)
    if write:
        _require(version == result["version"], "changed_plan")
        root = within_root(settings.reports, FOLDER)
        with exclusive_file_lock(root / "publisher.lock"):
            ref = write_object(settings, root, obj)
            receipt = ref["sha256"]
            _require(ref == _ref(receipt), "path")
    if receipt is None:
        return result | dict(status="planned")
    result["receipt"] = _ref(receipt)
    _require(status(settings, receipt) == result, "readback")
    return result | dict(status="published" if write else "verified")
