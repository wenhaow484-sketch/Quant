"""Bounded historical observations. The snapshot's open, high and low are session cumulative."""

from datetime import datetime

from . import minute_intraday as minute
from .minute_day_review_source import DAY, CODES
from .minute_snapshot_review_store import opening_matches

cents = minute._cents
PRICES = minute.PRICE
SIDES = ("panda", "ifind")
POLICY = dict(research_ready=False, execution_eligible=False, minute_eligible=False, replaces_minutes=False)


def bounds(bar):
    shares = int(bar["volume"])
    amount = cents(bar["amount"])
    low, high = (cents(bar[k]) * shares for k in ("low", "high"))
    gap = max(low - amount, amount - high, 0)
    return dict(
        amount_cents=amount,
        low_times_shares_cents=low,
        high_times_shares_cents=high,
        amount_minus_lower_cents=amount - low,
        amount_minus_upper_cents=amount - high,
        below_lower_cents=max(0, low - amount),
        above_upper_cents=max(0, amount - high),
        outside_cents=gap,
        outside_exact=gap > 0,
        outside_over_one_yuan=gap > 100,
    )


def _prefix(tag, fields):
    return {tag + "_" + k: v for k, v in fields.items()}


def _aggregate(running, bar):
    if not bar["volume"]:
        return running
    if running is None:
        return [bar[k] for k in PRICES]
    return [running[0], max(running[1], bar["high"]), min(running[2], bar["low"]), bar["close"]]


def _point(point):
    return dict(
        snapshot_time=point["time"] if point else None,
        snapshot_cumulative_shares=point["volume"] if point else None,
        snapshot_cumulative_amount_cents=point["amount_cents"] if point else None,
        **dict(
            zip(
                (
                    "snapshot_cumulative_open",
                    "snapshot_cumulative_high",
                    "snapshot_cumulative_low",
                    "snapshot_latest",
                ),
                point["ohlc"] if point else [None] * 4,
                strict=True,
            )
        ),
    )


def _first(points, row):
    """Both sides of the boundary must show the same cumulative snapshot, with no earlier minute activity."""
    first = DAY + " 09:37:00"
    before = [p for p in points if DAY + " 09:36:00" <= p["time"] < first]
    after = [p for p in points if first < p["time"] <= DAY + " 09:38:06"]
    if (
        row["time"] != first
        or not opening_matches(row)
        or not before
        or not after
        or len(before) + len(after) != len(points)
        or any(
            p["ohlc"] != [row["panda"][k] for k in PRICES]
            or p["volume"] != row["ifind_total"]["volume"]
            or p["amount_cents"] != row["ifind_total"]["amount_cents"]
            for p in points
        )
    ):
        raise ValueError("day_review_missing_first_window_evidence")
    return dict(
        last_snapshot_before_boundary=before[-1]["time"],
        first_snapshot_after_boundary=after[0]["time"],
        snapshots_before_boundary=len(before),
        snapshots_after_boundary=len(after),
    )


def _witness(row, selected, running):
    t = row["time"]
    if selected is None:
        return dict(snapshot_scope="outside_review_target", snapshot_age_seconds=None, **_point(None))
    if any(selected[k] != v for k, v in row.items()):
        raise ValueError("day_review_changed_selected_minute")
    point = selected["snapshot"]
    if point is None:
        if t != DAY + " 09:31:00" or row["panda_total"]["volume"] or not selected["unobserved_zero_activity"]:
            raise ValueError("day_review_unexplained_missing_snapshot")
        return dict(snapshot_scope="unobserved_zero_activity", snapshot_age_seconds=None, **_point(None))
    age = int((datetime.fromisoformat(t) - datetime.fromisoformat(point["time"])).total_seconds())
    if (
        age != selected["age_seconds"]
        or not (0 if t.endswith("15:00:00") else 1) <= age < 60
        or point["ohlc"] != running
        or point["volume"] != row["ifind_total"]["volume"]
        or point["amount_cents"] != row["ifind_total"]["amount_cents"]
        or abs(point["amount_cents"] - row["panda_total"]["amount_cents"]) > 50
    ):
        raise ValueError("day_review_unreconciled_snapshot")
    return dict(snapshot_scope="observed_cumulative", snapshot_age_seconds=age, **_point(point))


def _daily(code, item, case, trade_count, aggregated, totals):
    daily = case["daily"]
    frozen = item["daily_evidence"]
    prices = {k: daily[k] for k in PRICES}
    if (
        frozen["plain_ohlc"] != prices
        or item["frozen_ohlc"] != prices
        or aggregated["panda"] != [prices[k] for k in PRICES]
        or trade_count != frozen["num_trades"]
        or trade_count != item["ifind_daily_trades"]
        or trade_count != item["plain_trades"]
        or trade_count != case["sources"]["daily_count"]
        or totals["panda"]["volume"] != daily["volume"]
        or daily["volume"] != frozen["shares"]
        or totals["panda"]["amount_cents"] != cents(daily["amt"])
        or cents(daily["amt"]) != frozen["amount_cents"]
        or cents(daily["amt"]) - totals["ifind"]["amount_cents"] != (30 if code == CODES[0] else 0)
        or (code == CODES[1] and aggregated["ifind"] != aggregated["panda"])
    ):
        raise ValueError("day_review_unreconciled_daily_facts")
    result = dict(
        daily_num_trades=trade_count,
        day_amount_cents=cents(daily["amt"]),
        day_shares=int(daily["volume"]),
        **_prefix("daily", prices),
    )
    for tag in SIDES:
        result.update(_prefix(tag + "_active_bar", dict(zip(PRICES, aggregated[tag], strict=True))))
        result[tag + "_day_minus_minute_amount_cents"] = (
            result["day_amount_cents"] - totals[tag]["amount_cents"]
        )
    return result


def _stats(rows):
    stats = dict(
        minutes=len(rows),
        active_minutes=sum(r["has_trade"] for r in rows),
        leading_empty=sum(r["leading_empty"] for r in rows),
        amount_differences=sum(r["panda_minus_ifind_cents"] != 0 for r in rows),
        observed_endpoints=sum(bool(r["snapshot_time"]) for r in rows),
        unobserved_zero_activity=sum(r["snapshot_scope"] == "unobserved_zero_activity" for r in rows),
        largest_abs_minute_gap_cents=max(abs(r["panda_minus_ifind_cents"]) for r in rows),
        largest_abs_cumulative_gap_cents=max(abs(r["cumulative_gap_cents"]) for r in rows),
        observed_minus_50=sum(bool(r["snapshot_time"]) and r["cumulative_gap_cents"] == -50 for r in rows),
        observed_plus_50=sum(bool(r["snapshot_time"]) and r["cumulative_gap_cents"] == 50 for r in rows),
        active_price_disagreements=sum(bool(r["price_fields"]) and r["has_trade"] for r in rows),
        untraded_display_disagreements=sum(bool(r["price_fields"]) and not r["has_trade"] for r in rows),
        eligible_minutes=0,
    )
    for tag in SIDES:
        gaps = [r[tag + "_outside_cents"] for r in rows]
        stats.update(
            _prefix(
                tag,
                dict(
                    outside_exact=sum(g > 0 for g in gaps),
                    outside_over_one_yuan=sum(g > 100 for g in gaps),
                    outside_sum_cents=sum(gaps),
                    outside_max_cents=max(gaps),
                    below_lower_sum_cents=sum(r[tag + "_below_lower_cents"] for r in rows),
                    above_upper_sum_cents=sum(r[tag + "_above_upper_cents"] for r in rows),
                ),
            )
        )
    return stats


def inspect(code, case, item, decision, points, refs):
    opening = code == CODES[0]
    status = "first_trade_snapshot_supports_panda" if opening else "cumulative_half_yuan_day_exact"
    labels = minute.session(DAY).strftime("%Y-%m-%d %H:%M:%S").tolist()
    expected = [labels[6]] if opening else labels
    if (
        code not in CODES
        or decision["stock_code"] != code
        or decision["day"] != DAY
        or decision["status"] != status
        or [r["time"] for r in case["minutes"]] != labels
        or [r["time"] for r in decision["rows"]] != expected
        or decision["daily"] != case["daily"]
        or decision["research_ready"] is not False
        or decision["replaces_minutes"] is not False
    ):
        raise ValueError("day_review_invalid_case_or_labels")
    selected = {r["time"]: r for r in decision["rows"]}
    key = dict(trade_date=DAY, stock_code=code, security_id=code, **POLICY)
    provenance = {
        k: refs[k]
        for k in (
            "panda_receipt_sha256",
            "ifind_receipt_sha256",
            "snapshot_reply_sha256",
            "panda_observed_at",
            "ifind_observed_at",
            "snapshot_received_at",
        )
    }
    records = []
    trade_count = 0
    running = {tag: None for tag in SIDES}
    totals = {tag: dict(amount_cents=0, volume=0) for tag in SIDES}
    for i, row in enumerate(case["minutes"]):
        p, q = row["panda"], row["ifind"]
        minute._minute(p, leading=not trade_count)
        minute._minute(q, leading=not trade_count)
        count = p["num_trades"]
        if (
            p["volume"] != q["volume"]
            or not minute._number(count)
            or int(count) != count
            or count < 0
            or bool(count) != bool(p["volume"])
        ):
            raise ValueError("day_review_changed_volume_or_count")
        trade_count += int(count)
        differences = [k for k in PRICES if p[k] != q[k]]
        if trade_count and differences != (["open", "high"] if opening and i == 6 else []):
            raise ValueError("day_review_other_price_dispute")
        record = (
            key
            | provenance
            | dict(
                bar_time=row["time"],
                has_trade=bool(count),
                leading_empty=not trade_count,
                price_fields=",".join(differences),
                panda_num_trades=int(count),
            )
        )
        for tag in SIDES:
            bar = row[tag]
            running[tag] = _aggregate(running[tag], bar)
            total = totals[tag]
            total["volume"] += int(bar["volume"])
            total["amount_cents"] += cents(bar["amount"])
            if row[tag + "_total"] != total:
                raise ValueError("day_review_cumulative_mismatch")
            record.update(_prefix(tag, {k: bar[k] for k in minute.FIELDS} | bounds(bar)))
            record.update(_prefix(tag + "_cumulative", total))
        gap = totals["panda"]["amount_cents"] - totals["ifind"]["amount_cents"]
        if abs(gap) > 50 or totals["panda"]["amount_cents"] % 100:
            raise ValueError("day_review_observed_amount_bound_failed")
        record.update(
            panda_minus_ifind_cents=cents(p["amount"]) - cents(q["amount"]),
            cumulative_gap_cents=gap,
            **_witness(row, selected.get(row["time"]), running["panda"]),
        )
        for tag in SIDES:
            record[tag + "_minus_snapshot_cents"] = (
                totals[tag]["amount_cents"] - record["snapshot_cumulative_amount_cents"]
                if record["snapshot_time"]
                else None
            )
            record[tag + "_minus_snapshot_shares"] = (
                totals[tag]["volume"] - record["snapshot_cumulative_shares"]
                if record["snapshot_time"]
                else None
            )
        records.append(record)
    stats = _stats(records)
    daily = _daily(code, item, case, trade_count, running, totals)
    first = next(r for r in case["minutes"] if r["panda"]["volume"])
    if opening:
        stats.update(_first(points, first))
    elif (
        stats["observed_endpoints"] != 239
        or stats["unobserved_zero_activity"] != 1
        or not stats["observed_minus_50"]
        or not stats["observed_plus_50"]
        or records[-1]["snapshot_time"] != labels[-1]
    ):
        raise ValueError("day_review_full_endpoints_incomplete")
    picks = {r["snapshot_time"]: r["bar_time"] for r in records if r["snapshot_time"]}
    ticks = [
        key
        | _point(p)
        | dict(selected_for=picks.get(p["time"]), snapshot_reply_sha256=refs["snapshot_reply_sha256"])
        for p in points
    ]
    if len({p["time"] for p in points}) != len(points) or not set(picks) <= {p["time"] for p in points}:
        raise ValueError("day_review_missing_tick")
    summary = dict(
        stock_code=code, first_active_label=first["time"], snapshot_count=len(points), **stats, **daily
    )
    coverage = (
        key
        | refs
        | summary
        | dict(
            original_status="daily_price_difference",
            comparison="disputed",
            snapshot_status=status,
            decision="observation_only",
            rejection_reason="amount_outside_displayed_range,unverified_trade_extrema",
        )
    )
    return coverage, records, ticks, summary
