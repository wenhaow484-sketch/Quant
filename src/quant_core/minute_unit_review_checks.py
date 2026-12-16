"""Keep reported data separate. No synthetic close, auction netting, relabeling or unit restoration."""

from collections import Counter
from .infra.hashing import fingerprint

from . import minute_crosscheck as daily, minute_intraday as minute
from .minute_unit_review_sources import FLAGS, REUSED


def validate(reader, task, ref):
    raw = reader.json(ref)
    endpoint = task["endpoint"]
    if endpoint != minute.ENDPOINT:
        record = daily._receipt(reader, ref, task)
        result = record["values"]
        for values in result.values():
            if any(v is None or v <= 0 for v in values.values()):
                raise ValueError("unit_review_incomplete_daily")
            if endpoint == daily.MARKET:
                if (
                    int(values["volume"]) != values["volume"]
                    or values["low"] > min(values["open"], values["close"])
                    or values["high"] < max(values["open"], values["close"])
                ):
                    raise ValueError("unit_review_invalid_daily")
                minute._cents(values["amt"])
            elif int(values[daily.traded.COUNT]) != values[daily.traded.COUNT]:
                raise ValueError("unit_review_fractional_count")
    else:
        result = minute.tables(raw, task)
        labels = minute.session(task["day"]).strftime("%Y-%m-%d %H:%M").tolist()
        for entry in result.values():
            table = entry["table"]
            if (
                entry["time"] != labels
                or set(table) != set(minute.FIELDS)
                or any(len(x) != 240 for x in table.values())
            ):
                raise ValueError("unit_review_incomplete_clock")
            active = False
            for i in range(240):
                bar = {k: table[k][i] for k in minute.FIELDS}
                minute._minute(bar, leading=not active)
                active |= bool(bar["volume"])
            if not active:
                raise ValueError("unit_review_no_external_activity")
    if set(result) != set(task["codes"]):
        raise ValueError("unit_review_missing_external_code")
    return dict(receipt=ref, observed_at=raw["observed_at"], values=result, charged=raw["result"]["dataVol"])


def _align(item, external):
    sums = [0, 0, 0, 0]
    stats = Counter()
    diffs = []
    active, shared = [], 0
    amounts = [[], []]
    for i, (p, post) in enumerate(
        zip(item["plain"].to_dict("records"), item["post"].to_dict("records"), strict=True)
    ):
        q = {k: external["table"][k][i] for k in minute.FIELDS}
        p100, q100 = minute._cents(p["amount"]), minute._cents(q["amount"])
        amounts[0].append(p100)
        amounts[1].append(q100)
        shares = int(p["volume"] - q["volume"])
        prices = [k for k in minute.PRICE if q[k] is None or abs(p[k] - q[k]) > 1e-6]
        dn = int(p["num_trades"] - post["num_trades"])
        da = p100 - minute._cents(post["amount"])
        if q["volume"]:
            active.append(q)
        has = bool(p["volume"] or q["volume"])
        shared += bool(has and not prices and shares == 0)
        sums[0] += shares
        sums[1] += p100 - q100
        sums[2] += dn
        sums[3] += da
        stats["active_union"] += has
        stats["display_price_differences"] += bool(prices and not has)
        stats["active_price_differences"] += bool(prices and has)
        stats["different_volume"] += bool(shares)
        stats["different_amount"] += p100 != q100
        stats["different_activity"] += bool(p["volume"]) != bool(q["volume"])
        stats["post_different_minutes"] += bool(dn or da)
        if prices or shares or p100 != q100 or dn or da or i in (0, 239):
            diffs.append(
                dict(
                    label=external["time"][i],
                    plain_native=p,
                    post_native_activity=post,
                    ifind=q,
                    price_fields=prices,
                    plain_minus_ifind_numeric_volume=shares,
                    plain_minus_ifind_numeric_amount_x100=p100 - q100,
                    cumulative_numeric_volume_gap=sums[0],
                    cumulative_numeric_amount_gap_x100=sums[1],
                    plain_minus_post_count=dn,
                    plain_minus_post_native_amount_x100=da,
                )
            )
    ohlc = dict(
        open=active[0]["open"],
        high=max(q["high"] for q in active),
        low=min(q["low"] for q in active),
        close=active[-1]["close"],
    )
    day = item["daily"]
    volume = sum(int(q["volume"]) for q in active)
    amount = sum(amounts[1])
    gap = int(day["volume"] - volume)
    money = minute._cents(day["amt"]) - amount
    auction = item["auction"]
    first, last = diffs[0], diffs[-1]
    opening = gap == first["plain_minus_ifind_numeric_volume"] == auction["shares"] > 0
    closing = (
        not last["plain_native"]["volume"]
        and not last["plain_native"]["num_trades"]
        and last["ifind"]["volume"] == -item["plain_minus_daily_volume_numeric"] > 0
    )
    return dict(
        same_active_price_volume=shared,
        comparable=2 * shared > stats["active_union"],
        different_minutes=sum(
            bool(
                r["price_fields"]
                or r["plain_minus_ifind_numeric_volume"]
                or r["plain_minus_ifind_numeric_amount_x100"]
            )
            for r in diffs
        ),
        **stats,
        ifind_active_ohlc=ohlc,
        ifind_shares=volume,
        ifind_amount_cents=amount,
        frozen_minus_ifind_shares=gap,
        frozen_minus_ifind_cents=money,
        ifind_active_ohlc_diff=[k for k in minute.PRICE if abs(ohlc[k] - day[k]) > 1e-6],
        amount_numeric_basis=minute._amount_rule(*amounts),
        first_and_day_gap_equal_auction_shares=opening,
        day_gap_equals_auction_amount=money == minute._cents(auction["amount_cny"]),
        final_ifind_shares_equal_plain_shortfall=closing,
        final_ifind_amount_matches_numeric_shortfall=closing
        and minute._cents(last["ifind"]["amount"]) == minute._cents(day["amt"]) - sum(amounts[0]),
        selected_first_last_and_differences=diffs,
    )


def assess(item, sources):
    code = item["stock_code"]
    values = {ep: v["values"][code] for ep, v in sources.items()}
    plain, post = item["plain"], item["post"]
    count = int(plain.num_trades.sum())
    post_count = int(post.num_trades.sum())
    day = item["daily"]
    residual = item["plain_minus_daily_volume_numeric"]
    delta = item["plain_minus_daily_amount_numeric"]
    if residual < 0 and delta < 0:
        reason = "ordinary_below_daily"
    elif residual > 0 and delta > 0:
        reason = "both_above_daily" if post.amount.sum() == plain.amount.sum() else "ordinary_above_daily"
    else:
        raise ValueError("unit_review_direction_changed")
    base = {k: v for k, v in item.items() if k not in ("plain", "post")}
    observed = values.get(daily.MARKET)
    official_count = values.get(daily.BASIC, {}).get(daily.traded.COUNT)
    high = values.get(minute.ENDPOINT)
    timing = (plain.num_trades != post.num_trades) | (plain.amount != post.amount)
    fields = None if observed is None else [k for k in daily.FIELDS if observed[k] != day[k]]
    return base | dict(
        classification=reason,
        post_numeric_amount_equals_daily=bool(post.amount.sum() == day["amt"]),
        plain_count=count,
        post_count=post_count,
        post_difference_minutes=int(timing.sum()),
        plain_last_native=plain.iloc[-1].to_dict(),
        post_last_activity=post.iloc[-1].to_dict(),
        ifind_daily=observed,
        ifind_count=official_count,
        daily_differing_fields=fields,
        count_matches_plain=None if official_count is None else official_count == count,
        count_matches_post=None if official_count is None else official_count == post_count,
        complete_evidence=len(values) == 3,
        reused_minutes_and_count=(item["day"], code) == REUSED,
        sources={ep: {k: v[k] for k in ("receipt", "observed_at", "charged")} for ep, v in sources.items()},
        observations=_align(item, high) if high else None,
        **FLAGS,
    )


def batch(data, group, known):
    rows = []
    for code in group[0]["codes"]:
        day = group[0]["day"]
        matched = {
            t["endpoint"]: known[fingerprint(t)]
            for t in group
            if code in t["codes"] and fingerprint(t) in known
        }
        if (day, code) == REUSED:
            matched.update(data["controls"])
        rows.append(assess(data["groups"][day][code], matched))
    return rows


def summary(rows):
    hf = [r["observations"] for r in rows if r["observations"] is not None]
    return dict(
        security_days=len(rows),
        directions=dict(Counter(r["classification"] for r in rows)),
        independent_daily=sum(r["ifind_daily"] is not None for r in rows),
        independent_daily_equal=sum(r["daily_differing_fields"] == [] for r in rows),
        independent_count=sum(r["ifind_count"] is not None for r in rows),
        counts_equal_plain=sum(r["count_matches_plain"] is True for r in rows),
        counts_equal_post=sum(r["count_matches_post"] is True for r in rows),
        high_frequency=len(hf),
        full_evidence=sum(r["complete_evidence"] for r in rows),
        comparable=sum(r["comparable"] for r in hf),
        volume_differences=sum(r["different_volume"] for r in hf),
        amount_differences=sum(r["different_amount"] for r in hf),
        active_price_differences=sum(r["active_price_differences"] for r in hf),
        matches_opening_shares=sum(r["first_and_day_gap_equal_auction_shares"] for r in hf),
        matches_final_shares=sum(r["final_ifind_shares_equal_plain_shortfall"] for r in hf),
        matches_final_amount=sum(r["final_ifind_amount_matches_numeric_shortfall"] for r in hf),
        admitted_sessions=0,
    )
