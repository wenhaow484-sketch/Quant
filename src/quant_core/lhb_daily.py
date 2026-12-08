"""核对并发布单个交易日的龙虎榜。空回不能当作交易所零披露。"""

from __future__ import annotations

from collections import defaultdict
from contextlib import ExitStack
import json
import math

import duckdb
import pandas as pd

from . import data_api, lhb_catalog
from .lhb_collect import Collector, capture_index, collect_history, plan, session, universe
from .lhb_quality import quality_day
from .lhb_source import DETAIL, LIST, read_frame
from .published_experiments import PublicationReader


def acceptance(coverage, events, seats):
    by_method = {row["method"]: row for row in coverage}
    if len(coverage) != 2 or set(by_method) != {LIST, DETAIL}:
        return "missing_interface"
    if any(row["state"] != "received" or row["target_rows"] < 1 for row in coverage):
        return "empty_or_incomplete"
    if any(
        row[field]
        for row in coverage
        for field in (
            "flagged_rows",
            "missing_identity",
            "placeholder_rows",
            "unmatched_rows",
            "ambiguous_rows",
            "supplement_conflicts",
        )
    ):
        return "reported_quality_issue"
    if by_method[LIST]["target_rows"] != len(events) or by_method[DETAIL]["target_rows"] != len(seats):
        return "coverage_count_mismatch"
    event_ids = {row["event_id"] for row in events}
    ranked = [row for row in seats if row["row_kind"] == "ranked_seat"]
    if (
        len(event_ids) != len(events)
        or not all(event_ids)
        or any(row["event_match"] != "matched" or row["event_id"] not in event_ids for row in seats)
    ):
        return "event_identity_mismatch"
    if {row["event_id"] for row in ranked} != event_ids:
        return "event_without_ranked_seats"
    keys = {(row["event_id"], row["side"], row["rank"]) for row in ranked}
    if len(keys) != len(ranked):
        return "duplicate_seat_rank"
    ranks = defaultdict(set)
    for row in ranked:
        ranks[row["event_id"], row["side"]].add(row["rank"])
        value = row["b_value"] if row["side"] == "buy" else row["s_value"]
        if pd.isna(value) or not math.isfinite(value) or value < 0:
            return "ranked_amount_missing"
    for key in event_ids:
        for side in ("buy", "sell"):
            if ranks[key, side] != {1, 2, 3, 4, 5}:
                return "rank_list_incomplete"
    return "accepted"


def read_day(settings, day):
    result = data_api.read_lhb(settings, day=day)
    coverage, events, seats = (result[k].to_dict("records") for k in ("coverage", "events", "seats"))
    return dict(day=day, state=acceptance(coverage, events, seats), events=len(events), seats=len(seats))


def check_capture(settings, day, capture):
    reader = PublicationReader(settings)
    group = reader.json(capture)["days"][day]
    receipts = {key: (ref, reader.json(ref)) for key, ref in group["receipts"].items()}
    with duckdb.connect(config={"threads": 1}) as db:
        pool = universe(settings, db, day, group["universe"])
        frames = {key: read_frame(settings, record, db) for key, (_, record) in receipts.items()}
    staged = quality_day(day, pool, frames, receipts)
    return acceptance(staged["lhb_coverage"], staged["lhb_events"], staged["lhb_seats"])


def update_day(settings, day):
    with session(settings), ExitStack() as stack:
        existing = read_day(settings, day)
        if existing["state"] == "accepted":
            return existing
        frozen = plan(settings, day, day, write=True)
        if set(frozen["days"]) != {day}:
            raise ValueError("lhb_day_missing_frozen_roster")
        previous = capture_index(settings, frozen) / (day[:7] + ".json")
        refresh = (
            previous.is_file()
            and check_capture(settings, day, json.loads(previous.read_bytes())) != "accepted"
        )
        collector = Collector(settings, stack, wait=False)
        for month, capture in collect_history(settings, frozen, collector, refresh=refresh):
            state = check_capture(settings, day, capture)
            if state != "accepted":
                raise ValueError(f"lhb_daily_{state}")
            lhb_catalog.publish_month(settings, month, capture)
    outcome = read_day(settings, day)
    if outcome["state"] != "accepted":
        raise ValueError("lhb_daily_readback_failed")
    return outcome
