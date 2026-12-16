"""Q-049. Recheck the complete, immutable Q-034 panel before attaching any opening results."""

from datetime import timedelta

import pandas as pd

from . import after_close_audit, closing_update, data_api, opening_auction
from . import premarket_clock as clock
from . import premarket_observations as observations
from . import premarket_ranks as rank
from . import premarket_study as study
from .infra.hashing import fingerprint

STUDY = study._ref("releases", "98d2af7969ad0118f2158239c8f8ac7e108d46cf376fea8230ba2772b3957e7c")
THROUGH, PENDING = "2026-12-15", "2026-12-16"
# Earlier than the twelve dates covered by the frozen opening audit. Q-031 base partitions only.
EARLY = {
    "2026-11-17": "672e1565e26b5eadd63215ccbc34930eb3c457705fd1a960706e9f6323462bea",
    "2026-11-18": "a88c9ce84ba35288b4b23996150993da4d7c52d10cace6be9dcaa7185cf41a2d",
    "2026-11-19": "67be9a7adadc12edfea811478b3d0b1b54ab909e0bc1438e7684906c35da28d2",
    "2026-11-20": "5146e6230b5030d6a657a98e1b6cb7c4c79622bfdc592459ec00e2f8aa095e48",
    "2026-11-23": "bad43bb2a771961470e605a68f8f41465af3acf9d0f2724dd8fb16d1d52f3ad7",
    "2026-11-24": "0e0c80b20795e1601f5dbfcaaea8b810643ad0b4b066bf1f3bd3b0cbf2dd31e7",
    "2026-11-25": "4671af4137ab1ec09ddfa23b74add251a6e72c246f5b225c0b26c052e2343d1c",
    "2026-11-26": "5ff1768187e01b4e29d757d38f6f0ebd7620e2739a1755e1feb1590c5cfd921e",
    "2026-11-27": "95a3e93c48696ba371211202714b9005f3630e5a61c36669a2d825f5f04bb663",
}
AUCTIONS = "3faa73ae34c534629c7a62da5962eb95056c56439fef56784329b443710a0798"


def require(ok, reason):
    if not ok:
        raise ValueError("capacity_" + reason)


def validate_panel(saved, replay):
    require(len(saved) == len(replay) and list(saved.columns) == list(replay.columns), "panel_shape")
    for name in replay:
        a, b = saved[name].reset_index(drop=True), replay[name].reset_index(drop=True)
        require(((a.isna() & b.isna()) | a.eq(b).fillna(False)).all(), "panel_" + name)


def slots(panel, prior, gate):
    """Fixed slots, even for late rows. No outcome argument and no replacement path."""
    result = []
    design = rank.policy()["design"]
    for method in rank.METHODS:
        column = method + "_rank"
        top = panel.loc[panel[column].le(6)].sort_values(column)
        require(top[column].tolist() == list(range(1, 7)) and top.eligible.all(), "rank_sequence")
        for item in top.to_dict("records"):
            place, code = int(item[column]), item["stock_code"]
            stamp = item["last_input"]
            checks = gate | dict(window_receipts=bool(item["clock_complete_and_timely"]))
            result.append(
                dict(
                    method=method,
                    rank=place,
                    stock_code=code,
                    score=float(item[method]),
                    group="primary" if place in design["primary_ranks"] else "reserve",
                    previous_close=str(prior.at[code, "close"]),
                    last_input=None if pd.isna(stamp) else clock.local(stamp).isoformat(),
                    timing=checks,
                    timely=all(checks.values()),
                    admitted=False,
                )
            )
    return result


def _window_records(reader, source):
    records = []
    for name, kind in (("releases", closing_update.KIND), ("audits", after_close_audit.KIND)):
        pairs = [(ref, reader.json(ref)) for ref in source["evidence"][name]]
        require(all(item["kind"] == kind for _, item in pairs), "timing_archive")
        records.append(pairs)
    return records


def frozen(inputs):
    reader = inputs.reader
    study._read(reader.settings, STUDY)
    doc = reader.json(STUDY)
    source = doc["inputs"]
    reg = reader.json(source["registration"])
    dates, calendar = reg["dates"], reg["calendar"]["2026"]
    finished = clock.local(doc["finished_at"])
    require(
        reg["policy"] == rank.policy()
        and reg["implementation"] == study._implementation()
        and reg["adjacent"] == reg["calendar"]
        and reg["target"] == PENDING
        and dates[-1] == THROUGH
        and dates[0] == "2026-11-02"
        and len(dates) == 32
        and len(doc["days"]) == len(dates) - rank.WINDOW + 1 == 22
        and finished.date().isoformat() == PENDING
        and finished < clock.cutoff(PENDING),
        "registration",
    )
    sessions = inputs.sessions(calendar)
    start = sessions.index(dates[0])
    require(sessions[start : start + len(dates) + 1] == dates + [PENDING], "calendar")
    close = reader.json(reg["refs"]["daily"])
    audit = reader.json(reg["refs"]["audit"])
    require(
        close["kind"] == closing_update.KIND
        and audit["kind"] == after_close_audit.KIND
        and close["dates"] == sorted(close["days"]) == dates
        and close["as_of"] == audit["day"] == THROUGH
        and audit["daily_release"] == reg["refs"]["daily"]
        and clock.local(close["published_at"])
        <= clock.local(audit["finished"])
        <= clock.local(reg["registered_at"]),
        "prior_data",
    )
    frames = {}
    for day in dates:
        entry, check = close["days"][day], audit["days"][day]["daily"]
        meta = reader.json(entry["source"])
        frame = inputs.quotes(day, entry["data"])
        require(
            check["ok"] is True
            and check["ref"] == entry["data"]
            and meta["trade_date"] == day
            and meta["calendar"] == calendar
            and len(frame) == check["expected"] == entry["summary"]["securities"],
            "daily_source",
        )
        frames[day] = rank.prepare(day, frame)
    releases, audits = _window_records(reader, source)
    saved = data_api.read_pinned_parquet(reader.file(source["candidates"]))
    require(len(saved) == doc["summary"]["rows"], "panel_length")
    rows = []
    for i, item in enumerate(doc["days"], start=rank.WINDOW):
        days = dates[i - rank.WINDOW : i]
        target = dates[i] if i < len(dates) else PENDING
        deadline = clock.cutoff(target)
        timing = study._timing(close, days, deadline, releases, audits)
        panel = rank.rank_window(days, frames, target, deadline)
        panel["published_on_time"] = bool(timing["releases"])
        panel["daily_check_on_time"] = bool(timing["daily_checks"])
        panel["trade_admitted"] = False
        require(study._count(panel, days[-1], target, timing) == item, "panel_counts")
        validate_panel(saved.loc[saved.trade_date == days[-1]], panel)
        gate = dict(
            window_release=bool(timing["releases"]),
            window_audit=bool(timing["daily_checks"]),
            registration=clock.local(reg["registered_at"]) < deadline,
            panel_seal=finished < deadline,
        )
        rows.append(
            dict(
                **item,
                window=days,
                cutoff=deadline.isoformat(),
                timing=gate,
                phase="pending" if target == PENDING else "elapsed",
                top=slots(panel, frames[days[-1]], gate),
                calendar=calendar,
                previous_quotes=close["days"][days[-1]]["data"],
            )
        )
    lineage = dict(
        study=STUDY,
        version=doc["version"],
        panel=source["candidates"],
        registration=source["registration"],
        registered_at=reg["registered_at"],
        finished_at=doc["finished_at"],
        policy=reg["policy"],
        refs=reg["refs"],
        study_programs=reg["implementation"],
        summary=doc["summary"],
    )
    return rows, lineage, close, audit


def historical_refs(rows, audit):
    refs = {}
    for row in rows:
        day = row["target"]
        require(
            (day <= THROUGH and row["phase"] == "elapsed") or (day == PENDING and row["phase"] == "pending"),
            "outcome_boundary",
        )
        if day == PENDING:
            continue
        if day in EARLY:
            digest = EARLY[day]
            refs[day] = dict(
                path=f"reports/{opening_auction.KIND}/manifests/{day}/{digest}.json", sha256=digest
            )
        else:
            entry = audit["days"][day]["opening_auction"]
            require(entry["ok"] is True, "auction_audit")
            refs[day] = entry["ref"]
    require(fingerprint(refs) == AUCTIONS, "auction_set")
    return refs


def attach(inputs, rows, close, audit, finished_at):
    """Q-031 checks the provider receipt, source identity, date and material daily revisions."""
    refs = historical_refs(rows, audit)
    for row in rows:
        day = row["target"]
        if day == PENDING:
            row["sources"] = None
            continue
        ref = refs[day]
        manifest = inputs.reader.json(ref)
        anchor = manifest["daily_source"]["identity"]
        ids = inputs.ids(anchor["path"], anchor["sha256"])
        before = [(s["stock_code"], s["rank"], s["method"]) for s in row["top"]]
        for slot in row["top"]:
            code = slot["stock_code"]
            slot["security_id"] = str(ids.get(code, code))
        entry = dict(ref=ref, expected=manifest["expected"], version=manifest["version"])
        observations._read_day(inputs, row, close, entry)
        require(before == [(s["stock_code"], s["rank"], s["method"]) for s in row["top"]], "substitution")
        row["sources"].update(identity=anchor, audited_opening=day not in EARLY, version=entry["version"])
        for slot in row["top"]:
            evidence = slot["evidence"]
            stamp = evidence["received_at"]
            evidence["by_panel_seal"] = bool(stamp and clock.local(stamp) <= clock.local(finished_at))
            evidence["same_session_receipt"] = bool(
                stamp
                and clock.local(stamp).date().isoformat() == day
                and clock.local(stamp) >= clock.cutoff(day) + timedelta(minutes=10)
            )
