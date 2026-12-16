"""Find and audit cumulative-volume disagreements. Snapshot and high-frequency ticks share a vendor."""

from bisect import bisect_left
from collections import Counter
from datetime import datetime, timedelta

from . import minute_snapshot_review as snapshot

KIND = "minute_boundary_v1"
PILOT = ("2024-07-16", "603307.SH")
MAX_CELLS = 2_500_000
MAX_REQUEST = 2_000_000


def _delta(row, field):
    return row["ifind_total"][field] - row["panda_total"][field]


def _time(row):
    return datetime.fromisoformat(row["time"])


def _episode(rows, start, stop):
    first, last = rows[start], rows[stop]
    flags = []
    if (_time(last) - _time(first)).total_seconds() != 60:
        flags.append("not_adjacent_wall_clock_minutes")
    if any(r["time"][11:16] in ("11:30", "13:01") for r in rows[start:stop + 1]):
        flags.append("lunch_boundary")
    if first["time"][11:16] == "09:31":
        flags.append("opening_auction")
    if last["time"][11:16] >= "14:57":
        flags.append("closing_auction")
    if abs(_delta(last, "amount_cents")) > 51:
        flags.append("cash_not_reconciled")
    return dict(first=start, last=stop, start=first["time"], end=last["time"],
                ifind_minus_panda_shares=_delta(first, "volume"),
                ifind_minus_panda_cents=_delta(first, "amount_cents"),
                end_share_gap=_delta(last, "volume"), end_gap_cents=_delta(last, "amount_cents"), flags=flags)


def episodes(rows):
    """A group starts when cumulative shares diverge and ends on the first exact rejoining label."""
    if len(rows) != 240:
        raise ValueError("incomplete_boundary_grid")
    spans = []
    start = None
    for i, row in enumerate(rows):
        if _delta(row, "volume") != 0:
            if start is None:
                start = i
        elif start is not None:
            spans.append(_episode(rows, start, i))
            start = None
    if start is not None or not spans:
        raise ValueError("day_not_comparable_to_boundary_review")
    return spans


def request(key, case):
    day, code = key
    spans = case["episodes"]
    lo = _time(case["minutes"][spans[0]["first"]]) - timedelta(seconds=72)
    hi = _time(case["minutes"][spans[-1]["last"]]) + timedelta(seconds=66)
    if not lo.date().isoformat() == day == hi.date().isoformat() or lo >= hi:
        raise ValueError("wrong_snapshot_day")
    upper = (int((hi - lo).total_seconds()) + 1) * len(snapshot.FIELDS)
    if upper > MAX_REQUEST:
        raise ValueError("oversized_snapshot_request")
    query = dict(codes=code, indicators=",".join(snapshot.FIELDS), starttime=str(lo), endtime=str(hi))
    return dict(day=day, code=code, query=query, endpoint=snapshot.ENDPOINT, upper=upper,
                spans=spans, spans_lunch=lo.hour < 12 and hi.hour >= 13)


def describe(tasks):
    spans = [span for t in tasks for span in t["spans"]]
    return dict(queries=len(tasks), quota_checks=len(tasks), http_upper=4 * len(tasks),
                market_cells=sum(t["upper"] for t in tasks), windows_spanning_lunch=sum(t["spans_lunch"] for t in tasks),
                episodes=len(spans), first_ifind_larger=sum(s["ifind_minus_panda_shares"] > 0 for s in spans),
                first_panda_larger=sum(s["ifind_minus_panda_shares"] < 0 for s in spans),
                flags=dict(Counter(f for s in spans for f in s["flags"])))


def _point(row, times, points):
    measured = snapshot._at(row, times, points)
    time = row["time"]
    position = bisect_left(times, time)
    measured["tick_exactly_on_label"] = points[position] if position < len(times) and times[position] == time else None
    measured["age_at_least_one_minute"] = measured["age_seconds"] is None or measured["age_seconds"] >= 60
    for side in ("ifind", "panda"):
        measured["supports_" + side] = bool(measured["snapshot"] and measured["age_seconds"] <= 60
                                           and snapshot._supports(measured, side, 51))
        measured[side + "_close_equals_latest"] = bool(measured["snapshot"]
                                                       and measured["snapshot"]["ohlc"][-1] == row[side]["close"])
    return measured


def _inspect(span, rows, times, points):
    first = _point(rows[span["first"]], times, points)
    last = _point(rows[span["last"]], times, points)
    flags = list(span["flags"])
    if first["age_at_least_one_minute"]:
        flags.append("first_time_uncertain")
    if last["age_at_least_one_minute"]:
        flags.append("last_time_uncertain")
    if first["tick_exactly_on_label"]:
        flags.append("exact_boundary_tick_excluded")
    if last["tick_exactly_on_label"]:
        flags.append("exact_rejoin_tick_excluded")
    selected = [s for s in ("ifind", "panda") if first["supports_" + s]]
    if first["age_at_least_one_minute"] or "closing_auction" in flags or "not_adjacent_wall_clock_minutes" in flags:
        vote = "clock_uncertain"
    elif len(selected) != 1:
        vote = "unresolved"
    else:
        vote = "supports_" + selected[0]
    rejoined = bool(not last["age_at_least_one_minute"] and last["supports_ifind"] and last["supports_panda"])
    return dict(first=first, last=last, flags=flags, boundary=vote, snapshot_supports_rejoin=rejoined,
                ordinary_and_high_frequency_rejoined=span["end_share_gap"] == 0)


def assess(task, case, response):
    points = snapshot.ticks(task, response)
    times = [p["time"] for p in points]
    results = [_inspect(s, case["minutes"], times, points) for s in task["spans"]]
    support = Counter(r["boundary"] for r in results)
    supported = support["supports_ifind"] + support["supports_panda"]
    return dict(
        status="supported" if supported == len(results) else "partial" if supported else "unresolved",
        same_vendor_as_high_frequency=True, independent_trade_feed=False, scope="cumulative_shares_and_amount_only",
        shifts_applied=False, original_status="disputed", replaces_minutes=False, research_ready=False,
        first_tick=times[0], last_tick=times[-1], tick_count=len(points), daily=case["daily"],
        first_boundary=dict(support), rejoined=sum(r["snapshot_supports_rejoin"] for r in results), rows=results,
    )
