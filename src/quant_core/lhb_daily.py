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
from .infra.publication import PublicationReader


# 严重异常波动披露的是投资者分类统计。两所分别使用从 0 或从 1 起的分类序号。
CUMULATIVE_TYPES = {
    "GCA1X", "GCJ1X", "GCA2X", "GCZ2X", "LCA50", "LCJ50", "LCA70", "LCZ70",
    "N0J04", "P0J04", "P0A03", "P0J03",
}


def _classified(event, rows):
    code = event.get("stock_code", "")
    if len(rows) != 5 or not code.endswith((".SH", ".SZ")):
        return False
    connect = "沪股通" if code.endswith(".SH") else "深股通"
    labels = ["自然人", "中小投资者", "其他自然人", "机构", connect]
    by_rank = {row["rank"]: row for row in rows}
    if set(by_rank) not in (set(range(5)), set(range(1, 6))):
        return False
    for rank, label in zip(sorted(by_rank), labels):
        row = by_rank[rank]
        if row["side"] != "cum" or row["stock_code"] != code or row["type"] != event["type"]:
            return False
        if row["agency"] not in ({label, label + "投资者"} if label in ("机构", connect) else {label}):
            return False
        for value in (row["b_value"], row["s_value"]):
            if pd.isna(value) or not math.isfinite(value) or value < 0:
                return False
    return True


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
    groups = defaultdict(list)
    for row in seats:
        if row["row_kind"] == "cumulative":
            groups[row["event_id"]].append(row)
        elif row["row_kind"] != "ranked_seat":
            return "invalid_detail_kind"
    required = set()
    for event in events:
        key = event["event_id"]
        if event.get("type") in CUMULATIVE_TYPES:
            if not _classified(event, groups[key]):
                return "investor_categories_incomplete"
        elif groups.get(key):
            return "unexpected_investor_categories"
        else:
            required.add(key)
    if {row["event_id"] for row in ranked} != required:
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
    for key in required:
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
        refresh = previous.is_file()
        if refresh:
            saved = json.loads(previous.read_bytes())
            if check_capture(settings, day, saved) == "accepted":
                lhb_catalog.publish_month(settings, day[:7], saved)
                outcome = read_day(settings, day)
                if outcome["state"] != "accepted":
                    raise ValueError("lhb_daily_readback_failed")
                return outcome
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
