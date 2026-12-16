"""Minute-level diagnostics on vendor time labels. No substitution, relabeling, interpolation or admission."""

from datetime import date, datetime
from decimal import Decimal
from math import isfinite

from .minute_opening import session, valid_clock
from .minute_source import PRICE
from .research_dataset import is_shsz_ashare

ENDPOINT = "high_frequency"
FIELDS = (*PRICE, "volume", "amount")
CELLS = 240 * len(FIELDS)
CONTRACT = "minute-intraday-v1"
MAX_CODES = 100


def task(day, codes):
    if (date.fromisoformat(day).isoformat() != day or not 0 < len(codes) <= MAX_CODES
            or codes != sorted(set(codes)) or not all(is_shsz_ashare(c) for c in codes)):
        raise ValueError("invalid_intraday_scope")
    query = dict(codes=",".join(codes), indicators=",".join(FIELDS), starttime=day + " 09:31:00",
                 endtime=day + " 15:00:00", functionpara=dict(Interval="1", Fill="Original", CPS="no",
                                                              Timeformat="BeiJingTime"))
    return dict(day=day, codes=codes, endpoint=ENDPOINT, kind="market", upper=CELLS * len(codes), query=query)


def tables(receipt, request):
    payload = receipt["result"]
    observed = datetime.fromisoformat(receipt["observed_at"])
    close = datetime.fromisoformat(request["day"] + "T15:00:00+08:00")
    if (receipt["endpoint"] != ENDPOINT or receipt["query"] != request["query"]
            or observed.utcoffset() is None or observed < close
            or type(payload.get("errorcode")) is not int or payload["errorcode"] != 0
            or type(payload.get("dataVol")) is not int or not 0 <= payload["dataVol"] <= request["upper"]
            or not isinstance(payload.get("tables"), list)):
        raise ValueError("invalid_intraday_receipt")
    if "datatype" in payload and sorted(d["itemid"] for d in payload["datatype"]) != sorted(FIELDS):
        raise ValueError("intraday_metadata_mismatch")
    for descriptor in payload.get("datatype", []):
        field, unit = descriptor["itemid"], descriptor.get("unit")
        allowed = {"volume": {"股", "shares"}, "amount": {"元", "CNY", "人民币元"}}.get(field, {"元", "元/股", "CNY"})
        if unit not in (None, "") and unit not in allowed:
            raise ValueError("unexpected_intraday_unit")
    mapping = {}
    for record in payload["tables"]:
        code = record["thscode"]
        if code not in request["codes"] or code in mapping:
            raise ValueError("unexpected_intraday_symbol")
        mapping[code] = record
    return mapping


def _cents(v):
    amount = Decimal(str(v)) * 100
    if not amount.is_finite() or amount < 0 or int(amount) != amount:
        raise ValueError("non_cent_amount")
    return int(amount)


def _number(v):
    return type(v) in (int, float) and isfinite(v)


def _minute(values, *, leading):
    volume, amount = values["volume"], values["amount"]
    if (not _number(volume) or volume < 0 or int(volume) != volume or not _number(amount)
            or amount < 0 or (volume > 0) != (amount > 0)):
        raise ValueError("invalid_activity")
    _cents(amount)
    prices = [values[k] for k in PRICE]
    if not volume and all(x is None for x in prices):
        return
    if (any(not _number(x) or x <= 0 for x in prices) or values["high"] < max(values["open"], values["close"])
            or values["low"] > min(values["open"], values["close"])
            or (leading and not volume and len(set(prices)) > 1)):
        raise ValueError("invalid_prices")


def _amount_rule(panda, external):
    """Check every original cumulative amount under ONE historical rounding convention."""
    if panda == external:
        return "exact"
    if any(c % 100 for c in panda):
        return "different"
    left = right = 0
    up = even = trunc = True
    for p, q in zip(panda, external, strict=True):
        left += p
        right += q
        nearest = (right + 50) // 100
        up &= left == nearest * 100
        even &= left == (nearest - int(right % 100 == 50 and nearest % 2 == 1)) * 100
        trunc &= left == right // 100 * 100
    if up or even:
        return "cumulative_nearest_yuan"
    return "cumulative_truncated_yuan" if trunc else "different"


def _opening(panda, other, daily_shares, external_shares, auction):
    # 这只检验两个原始量差是否与独立竞价股数相同，不把这笔股数或金额加进任一时点。
    first = int(panda[0]["volume"] - other[0]["volume"])
    gap = int(daily_shares - external_shares)
    auction_shares = auction.get("shares")
    if first == gap == 0:
        state = "same_first_volume_and_daily_total"
    elif first == gap and first > 0 and auction.get("status") == "traded" and first == auction_shares:
        state = "both_volume_gaps_equal_auction"
    else:
        state = "unexplained_first_or_total_volume"
    return dict(state=state, first_panda_minus_ifind_shares=first,
                daily_minus_ifind_shares=gap, auction=auction, aligned_by_adjustment=False)


def _reject(base, reason, **info):
    return base | dict(status="not_comparable", comparable=False, reason=reason, **info)


def _post_activity(item, panda, post, labels):
    """Use native amounts and counts only. Adjusted shares and quotes are not ordinary shares or prices."""
    if post is None or not valid_clock(post, session(item["day"]), item["stock_code"]):
        raise ValueError("changed_post_clock")
    rows = post[["num_trades", "amount"]].to_dict("records")
    changes, count_errors, amount_errors = {}, 0, 0
    for i, (p, q) in enumerate(zip(panda, rows, strict=True)):
        n, cents = q["num_trades"], _cents(q["amount"])
        if not _number(n) or int(n) != n or n < 0 or bool(n) != bool(cents):
            raise ValueError("invalid_post_activity")
        dn, dc = int(n - p["num_trades"]), cents - _cents(p["amount"])
        if dn or dc:
            changes[i] = dict(time=labels[i], plain_count=p["num_trades"], post_count=n,
                              plain_cents=_cents(p["amount"]), post_cents=cents,
                              post_minus_plain_count=dn, post_minus_plain_cents=dc)
        count_errors += bool(dn)
        amount_errors += bool(dc)
    impact = item["close_impact"]
    if (sum(q["num_trades"] for q in rows) != item["post_trades"]
            or count_errors != impact["count_difference_minutes"] or amount_errors != impact["amount_difference_minutes"]):
        raise ValueError("changed_post_activity")
    return changes


def _tail(item, panda, post, labels, other, missing, ifind_day, differences):
    changes = _post_activity(item, panda, post, labels)
    lunch = (set(changes) == {119, 120, 239}
             and all(changes[119][key] == -changes[120][key] != 0
                     for key in ("post_minus_plain_count", "post_minus_plain_cents")))
    daily = item["ifind_quote"]
    final = changes.get(239, {})
    shares, cents = other[-1]["volume"], _cents(other[-1]["amount"])
    gap = daily["volume"] - item["raw_shares"]
    localized = (
        missing == [labels[-1]] and (lunch or set(changes) == {239})
        and ifind_day["volume"] == daily["volume"] and not ifind_day["daily_minus_amount_cents"]
        and not ifind_day["price_differences"] and item["two_daily_sources_equal"]
        and shares == gap > 0 and final["post_cents"] == cents == item["daily_minus_raw_cents"]
        and item["ifind_daily_trades"] == item["post_trades"]
        and final["post_count"] == item["post_trades"] - item["plain_trades"] > 0
    )
    if localized:
        evidence = "exact_final_bar_shortfall"
    elif missing:
        evidence = "possible_missing_or_shifted_activity"
    elif (not changes and not gap and not shares and not panda[-1]["volume"]
          and item["level"] == "last_trade_differs_from_display"
          and other[-1]["close"] == panda[-1]["close"] == daily["close"]
          and ifind_day["ohlc"]["close"] == item["close_impact"]["traded_close"] != daily["close"]
          and not any(d["activity_difference"] or d["ifind_minus_panda_shares"] for d in differences)):
        evidence = "both_last_trades_differ_from_display"
    else:
        evidence = "unresolved_close"
    return dict(
        evidence=evidence, missing_times=missing, ifind_last_close=other[-1]["close"],
        plain_last_display=panda[-1]["close"], daily_close=daily["close"],
        ifind_final_shares=shares, ifind_final_cents=cents, daily_minus_plain_shares=gap,
        daily_minus_plain_cents=item["daily_minus_raw_cents"], prior_impact=item["close_impact"],
        post_activity_differences=list(changes.values()), offsetting_lunch_differences=lunch,
        other_different_minutes=sum(d["time"] != labels[-1] for d in differences),
    )


def compare(item, bars, table, auction, *, post=None):
    day, code = item["day"], item["stock_code"]
    grid = session(day)
    labels = grid.strftime("%Y-%m-%d %H:%M").tolist()
    if not valid_clock(bars, grid, code):
        raise ValueError("changed_original_intraday_clock")
    base = dict(day=day, stock_code=code, security_id=item["security_id"], source_level=item["level"],
                category=item["category"], prior_review=item["previous_review"],
                research_ready=False, original_status_unchanged=True)
    if not table:
        return _reject(base, "missing_ifind_security")
    times = table.get("time") or []
    if table.get("thscode") != code or times != labels:
        return _reject(base, "invalid_ifind_clock", observed_rows=len(times),
                       missing_times=[t for t in labels if t not in times])
    data = table.get("table")
    if (not isinstance(data, dict) or set(data) != set(FIELDS) or
            any(not isinstance(v, list) or len(v) != 240 for v in data.values())):
        return _reject(base, "invalid_ifind_columns")
    other = [dict(zip(FIELDS, values, strict=True)) for values in zip(*(data[k] for k in FIELDS), strict=True)]
    panda = bars[[*FIELDS, "num_trades"]].to_dict("records")
    active_seen = False
    for i, (p, q) in enumerate(zip(panda, other, strict=True)):
        _minute(p, leading=False)
        if (not _number(p["num_trades"]) or int(p["num_trades"]) != p["num_trades"] or p["num_trades"] < 0
                or (p["volume"] > 0) != (p["num_trades"] > 0)):
            raise ValueError("invalid_panda_count")
        try:
            _minute(q, leading=not active_seen)
        except ValueError as exc:
            return _reject(base, str(exc), first_invalid_at=labels[i])
        active_seen |= q["volume"] > 0
    if (sum(p["volume"] for p in panda) != item["raw_shares"]
            or sum(p["num_trades"] for p in panda) != item["plain_trades"]
            or sum(_cents(p["amount"]) for p in panda) != _cents(item["raw_amount_cny"])):
        raise ValueError("changed_panda_minute_aggregate")
    if not active_seen:
        return _reject(base, "empty_ifind_session")
    minutes = [m for m in other if m["volume"]]
    ohlc = dict(open=minutes[0]["open"], high=max(m["high"] for m in minutes),
                low=min(m["low"] for m in minutes), close=minutes[-1]["close"])
    daily = item["ifind_quote"]
    total = sum(m["volume"] for m in other)
    opening = _opening(panda, other, daily["volume"], total, auction)
    p_cents, q_cents = [[_cents(m["amount"]) for m in series] for series in (panda, other)]
    amount_rule = _amount_rule(p_cents, q_cents)
    amount_gap = _cents(daily["amt"]) - sum(q_cents)
    # 同历史 ifind_compare.same_daily_amount。只在一方报告整元时允许半元界限，原始分差保留。
    day_amount = "different"
    if amount_gap == 0:
        day_amount = "exact"
    elif abs(amount_gap) <= 50 and (sum(q_cents) % 100 == 0 or _cents(daily["amt"]) % 100 == 0):
        day_amount = "one_whole_yuan_source_within_half_yuan"
    ifind_day = dict(ohlc=ohlc, volume=total, amount_cents=sum(q_cents), daily_minus_amount_cents=amount_gap,
                     amount_basis=day_amount,
                     price_differences=[k for k in PRICE if abs(ohlc[k] - daily[k]) > 1e-6],
                     reference=daily)
    price_mismatch = later_display = leading_display = volume_mismatch = amount_mismatch = activity_mismatch = 0
    active_matches = cumulative = 0
    differences, end = [], []
    leading = True
    for i, (p, q) in enumerate(zip(panda, other, strict=True)):
        active = bool(p["volume"] or q["volume"])
        leading &= not active
        fields = [k for k in PRICE if q[k] is None or abs(p[k] - q[k]) > 1e-6]
        volume = int(q["volume"] - p["volume"])
        amount = q_cents[i] - p_cents[i]
        cumulative += amount
        changed = bool(p["volume"]) != bool(q["volume"])
        activity_mismatch += changed
        volume_mismatch += volume != 0
        amount_mismatch += amount != 0
        price_mismatch += bool(fields) and active
        leading_display += bool(fields) and leading
        later_display += bool(fields) and not active and not leading
        active_matches += active and not fields and not volume and not changed
        detail = dict(time=labels[i], panda=p, ifind=q, price_fields=fields, activity_difference=changed,
                      leading_empty=leading, ifind_minus_panda_shares=volume, ifind_minus_panda_cents=amount,
                      cumulative_gap_cents=cumulative)
        if fields or volume or amount:
            differences.append(detail)
        if i >= 236:
            end.append(detail)
    # The known counterexamples may disagree at the close. Never use a match at another time to repair them.
    active_bars = sum(bool(p["volume"] or q["volume"]) for p, q in zip(panda, other, strict=True))
    comparable = 2 * active_matches > active_bars and opening["state"] != "unexplained_first_or_total_volume"
    matches = (comparable and not price_mismatch and not later_display and not activity_mismatch
               and not volume_mismatch and amount_rule != "different" and not ifind_day["price_differences"]
               and total == daily["volume"] and day_amount != "different")
    missing = [d["time"] for d in differences if not d["panda"]["volume"] and d["ifind"]["volume"] > 0]
    tail = None
    if item["category"] == "close_difference":
        status = "close_quarantined"
        tail = _tail(item, panda, post, labels, other, missing, ifind_day, differences)
    elif matches:
        status = "same_label_daily_reconciled"
    elif opening["state"] == "both_volume_gaps_equal_auction":
        status = "opening_scope_difference"
    else:
        status = "disputed"
    return base | dict(
        status=status, comparable=comparable, exact_clock=True, active_price_volume_matches=active_matches,
        active_time_labels=active_bars, matched_same_labels=matches, leading_display_differences=leading_display,
        traded_price_differences=price_mismatch, later_display_differences=later_display,
        activity_differences=activity_mismatch, volume_differences=volume_mismatch,
        amount_differences=amount_mismatch, amount_basis=amount_rule, opening=opening,
        first_minute=dict(panda=panda[0], ifind=other[0]), close_window=end,
        ifind_observed_day=ifind_day, differences=differences,
        possible_missing_panda_times=missing, close_review=tail,
    )
