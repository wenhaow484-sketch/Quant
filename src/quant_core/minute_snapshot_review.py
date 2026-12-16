"""Independent snapshots for three approved security-days. Never synthesise ticks or change a minute."""

from bisect import bisect_left, bisect_right
from datetime import datetime

from . import minute_intraday as intraday

KIND = "minute_snapshot_review_v1"
ENDPOINT = "snap_shot"
FIELDS = ("open", "high", "low", "latest", "volume", "amount")
# The licence includes older history. This specific plan intentionally covers three named disputes only.
OPEN = ("2026-12-15", "688184.SH")
FULL = ("2026-12-15", "688581.SH")
BOUNDARY = ("2026-12-08", "603557.SH")
WINDOWS = (
    (OPEN, "09:35:48", "09:38:06", ("09:37",)),
    (FULL, "09:29:50", "15:01:00", ()),
    (BOUNDARY, "09:35:48", "09:39:06", ("09:37", "09:38")),
    (BOUNDARY, "11:27:48", "11:31:06", ("11:29", "11:30")),
    (BOUNDARY, "13:30:48", "13:34:06", ("13:32", "13:33")),
    (BOUNDARY, "14:51:48", "14:55:06", ("14:53", "14:54")),
)


def task(position):
    if type(position) is not int or not 0 <= position < len(WINDOWS):
        raise ValueError("snapshot_outside_approved_plan")
    (day, code), first, last, labels = WINDOWS[position]
    start, end = day + " " + first, day + " " + last
    seconds = int((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()) + 1
    body = dict(codes=code, indicators=",".join(FIELDS), starttime=start, endtime=end)
    return dict(position=position, day=day, code=code, query=body, endpoint=ENDPOINT,
                labels=list(labels), upper=seconds * len(FIELDS))


def ticks(request, response):
    """Bound both reported cost and the seconds grid. Identical repeated timestamps are inspected only once."""
    spent = response.get("dataVol")
    if (type(spent) is not int or not 0 <= spent <= request["upper"]
            or type(response.get("errorcode")) is not int or response["errorcode"] != 0):
        raise ValueError("invalid_snapshot_billing_or_response")
    if not response.get("tables"):
        raise ValueError("empty_snapshot")
    if not isinstance(response["tables"], list) or len(response["tables"]) != 1:
        raise ValueError("unexpected_snapshot_table_count")
    if "datatype" in response:
        if sorted(x["itemid"] for x in response["datatype"]) != sorted(FIELDS):
            raise ValueError("unexpected_snapshot_metadata")
        for entry in response["datatype"]:
            unit = entry.get("unit")
            expected = {"volume": ("股", "shares"), "amount": ("元", "CNY", "人民币元")}.get(
                entry["itemid"], ("元", "CNY", "元/股"))
            if unit and unit not in expected:
                raise ValueError("wrong_snapshot_units")
    table = response["tables"][0]
    times, data = table["time"], table["table"]
    if (table["thscode"] != request["code"] or not isinstance(times, list) or not times
            or not isinstance(data, dict) or set(data) != set(FIELDS)
            or any(not isinstance(v, list) or len(v) != len(times) for v in data.values())
            or spent != len(times) * len(FIELDS)):
        raise ValueError("snapshot_shape_or_cost_mismatch")
    result = []
    for i, stamp in enumerate(times):
        if (not isinstance(stamp, str) or not request["query"]["starttime"] <= stamp <= request["query"]["endtime"]
                or datetime.fromisoformat(stamp).strftime("%Y-%m-%d %H:%M:%S") != stamp):
            raise ValueError("invalid_snapshot_clock")
        row = {k: data[k][i] for k in FIELDS}
        if (any(not intraday._number(v) or v < 0 for v in row.values()) or int(row["volume"]) != row["volume"]
                or bool(row["volume"]) != bool(row["amount"])):
            raise ValueError("invalid_snapshot_activity")
        if row["volume"] and (row["high"] < max(row["latest"], row["open"]) or
                              row["low"] > min(row["latest"], row["open"]) or row["low"] <= 0):
            raise ValueError("invalid_snapshot_prices")
        point = dict(time=stamp, ohlc=[row[k] for k in FIELDS[:4]], volume=int(row["volume"]),
                     amount_cents=intraday._cents(row["amount"]))
        if result:
            prior = result[-1]
            if point == prior:
                continue
            if (stamp <= prior["time"] or point["volume"] < prior["volume"]
                    or point["amount_cents"] < prior["amount_cents"]):
                raise ValueError("conflicting_or_decreasing_snapshot")
            if prior["volume"] and (row["open"] != prior["ohlc"][0] or row["high"] < prior["ohlc"][1]
                                    or row["low"] > prior["ohlc"][2]):
                raise ValueError("non_cumulative_snapshot_prices")
        result.append(point)
    return result


def minutes(day, panda, high_frequency):
    labels = intraday.session(day).strftime("%Y-%m-%d %H:%M:%S").tolist()
    if high_frequency["time"] != [d[:16] for d in labels]:
        raise ValueError("changed_ifind_labels")
    raw = panda[[*intraday.FIELDS, "num_trades"]].to_dict("records")
    cumulative = {"panda": [0, 0], "ifind": [0, 0]}
    rows = []
    for i, (stamp, p) in enumerate(zip(labels, raw, strict=True)):
        q = {k: high_frequency["table"][k][i] for k in intraday.FIELDS}
        record = dict(time=stamp, panda=p, ifind=q)
        for source, row in (("panda", p), ("ifind", q)):
            total = cumulative[source]
            total[0] += int(row["volume"])
            total[1] += intraday._cents(row["amount"])
            record[source + "_total"] = dict(volume=total[0], amount_cents=total[1])
        rows.append(record)
    return rows


def _at(row, times, points):
    end = row["time"]
    # Calibrated end labels. All except the close exclude snapshots at exactly the boundary.
    i = (bisect_right if end.endswith("15:00:00") else bisect_left)(times, end) - 1
    point = points[i] if i >= 0 else None
    age = int((datetime.fromisoformat(end) - datetime.fromisoformat(times[i])).total_seconds()) if point else None
    observation = row | dict(snapshot=point, age_seconds=age)
    for side in ("panda", "ifind"):
        total = row[side + "_total"]
        observation[side + "_minus_snapshot"] = (
            {k: total[k] - point[k] for k in ("volume", "amount_cents")} if point else None)
    return observation


def _supports(row, side, cents):
    gap = row[side + "_minus_snapshot"]
    return bool(gap and gap["volume"] == 0 and abs(gap["amount_cents"]) <= cents)


def _opening(row, daily):
    observed = row["snapshot"]
    for side in ("panda", "ifind"):
        prices = [row[side][k] for k in intraday.PRICE]
        row[side + "_ohlc_matches_snapshot"] = bool(observed and observed["ohlc"] == prices)
        row[side + "_open_matches_daily"] = prices[0] == daily["open"]
        row["supports_" + side] = bool(observed and row["age_seconds"] < 60 and _supports(row, side, 50)
                                      and row[side + "_ohlc_matches_snapshot"] and row[side + "_open_matches_daily"])
    return "first_trade_snapshot_supports_panda" if row["supports_panda"] else "first_trade_unresolved"


def _full(rows, daily, points):
    # No inferred tick before the first observation. Keep the historical zero-activity exception explicit.
    for row in rows:
        both_zero = all(row[k + "_total"] == {"volume": 0, "amount_cents": 0} for k in ("panda", "ifind"))
        row["unobserved_zero_activity"] = row["snapshot"] is None and both_zero
        for side in ("panda", "ifind"):
            row["supports_" + side] = _supports(row, side, 50)
    last = rows[-1]
    expected = dict(volume=int(daily["volume"]), amount_cents=intraday._cents(daily["amt"]))
    close_seen = points[-1]["time"] >= last["time"] and last["snapshot"] is not None
    equal = close_seen and all(last["snapshot"][k] == v for k, v in expected.items())
    gaps = [r["panda_minus_snapshot"]["amount_cents"] for r in rows if r["snapshot"]]
    summary = dict(
        points=len(rows), observed_endpoints=len(gaps),
        unobserved_zero_activity=sum(r["unobserved_zero_activity"] for r in rows),
        within_half_yuan=sum(abs(g) <= 50 for g in gaps), ties_below=gaps.count(-50), ties_above=gaps.count(50),
        max_gap_cents=max(map(abs, gaps), default=None), daily_closing_totals=expected,
        snapshot_day_exact=equal, closing_tick_coverage=close_seen,
        whole_yuan_cumulative=all(r["panda_total"]["amount_cents"] % 100 == 0 for r in rows),
    )
    for side in ("panda", "ifind"):
        summary[side + "_day_exact"] = expected == last[side + "_total"]
        summary[side + "_supported_points"] = sum(r["supports_" + side] for r in rows)
    supported = (len(rows) == 240 and equal and summary["whole_yuan_cumulative"] and summary["panda_day_exact"]
                 and all(r["unobserved_zero_activity"] or r["supports_panda"] for r in rows))
    return ("cumulative_half_yuan_day_exact" if supported else "cumulative_unresolved"), summary


def _boundary(rows):
    first, second = rows
    for r in rows:
        for side in ("panda", "ifind"):
            r["supports_" + side] = bool(r["snapshot"] and r["age_seconds"] <= 60 and _supports(r, side, 51))
    if first["supports_ifind"] and not first["supports_panda"]:
        return "boundary_supports_ifind"
    if first["supports_panda"] and not first["supports_ifind"]:
        return "boundary_supports_panda"
    return "boundary_unresolved"


def assess(request, case, response):
    points = ticks(request, response)
    times = [p["time"] for p in points]
    selected = [row for row in case["minutes"] if not request["labels"] or row["time"][11:16] in request["labels"]]
    if len(selected) != (len(request["labels"]) or 240):
        raise ValueError("wrong_minute_selection")
    rows = [_at(row, times, points) for row in selected]
    daily = case["daily"]
    summary = {}
    key = (request["day"], request["code"])
    if key == OPEN:
        status = _opening(rows[0], daily)
    elif key == FULL:
        status, summary = _full(rows, daily, points)
    elif key == BOUNDARY:
        status = _boundary(rows)
    else:
        raise ValueError("snapshot_outside_approved_plan")
    return dict(status=status, day=request["day"], stock_code=request["code"], first_tick=times[0],
                last_tick=times[-1], observed_ticks=len(points), summary=summary, rows=rows,
                daily=daily, original_status="disputed", replaces_minutes=False, research_ready=False)
