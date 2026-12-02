"""Offline cross-vendor check on the exact candidate list. Amount comparisons use integer cents."""

import argparse
from collections import Counter
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from ifind_data import COUNT, queries, receipt, scope
from quant_core.config import load_settings
from quant_core.lake import sha256
from quant_core.market_factor_store import write_object
from quant_core.minute_opening import raw_stocks, session, valid_clock
from quant_core.minute_source import KIND, PRICE
from quant_core.published_experiments import PublicationReader


def cents(amount):
    values = np.asarray(amount, dtype=float)
    rounded = np.rint(values * 100)
    if np.any(~np.isfinite(values)) or np.any(values < 0) or np.any(abs(values * 100 - rounded) > 1e-5):
        raise ValueError("invalid_monetary_precision")
    return rounded.astype("int64")


def amount_basis(panda, other):
    """Require exact cents, or reproduce every published cumulative whole-yuan observation."""
    left, right = cents(panda), cents(other)
    if np.array_equal(left, right):
        return "exact"
    if np.all(left % 100 == 0):
        total = np.cumsum(right)
        up = (total + 50) // 100
        even = up - ((total % 100 == 50) & (up % 2 == 1))
        if any(np.array_equal(np.cumsum(left) // 100, candidate) for candidate in (up, even)):
            return "cumulative_nearest_yuan"
        if np.array_equal(np.cumsum(left) // 100, total // 100):
            return "cumulative_truncated_yuan"
    return "different"


def same_daily_amount(a, b):
    left, right = (int(v) for v in cents([a, b]))
    return left == right or ((left % 100 == 0 or right % 100 == 0) and abs(left - right) <= 50)


def day_tables(result, requested):
    out = {}
    for t in result.get("tables") or []:
        code = t["thscode"]
        if code not in requested or code in out:
            raise ValueError("unexpected_ifind_membership")
        out[code] = t
    return out


def compare(day, candidate, bars, minute, daily, count):
    code = candidate["stock_code"]
    reasons = []
    row = dict(
        stock_code=code,
        security_id=candidate["security_id"],
        raw=candidate["raw"],
        first_traded_at=candidate["first_traded_at"],
        leading=candidate["leading"],
        daily_trades=candidate["daily_trade_count"],
        reasons=reasons,
    )
    grid = session(day)
    if not valid_clock(bars, grid, code):
        raise ValueError("ordinary_raw_keys_changed")
    if not all((minute, daily, count)):
        reasons.append("missing_ifind_security")
        return row
    if minute["time"] != grid.strftime("%Y-%m-%d %H:%M").tolist() or daily.get("time") != [day]:
        reasons.append("ifind_session_grid")
        return row
    m = pd.DataFrame(minute["table"], dtype=float)
    d = pd.DataFrame(daily["table"], dtype=float)
    n = count["table"].get(COUNT)
    if len(m) != 240 or len(d) != 1 or n is None or len(n) != 1 or n[0] is None:
        reasons.append("incomplete_ifind_fields")
        return row
    d = d.iloc[0]
    q = m[["volume", "amount"]]
    if not np.isfinite(q.to_numpy()).all() or not np.isfinite(d.to_numpy()).all():
        reasons.append("missing_ifind_values")
        return row
    p_active = bars.num_trades.gt(0)
    active = m.volume.gt(0) & m.amount.gt(0)
    zero = q.eq(0).all(axis=1)
    leading = pd.Series(np.arange(240) < candidate["leading"])
    if (
        not (active | zero).all()
        or not np.array_equal(p_active, active)
        or not np.array_equal(bars.volume.gt(0) & bars.amount.gt(0), p_active)
    ):
        reasons.append("minute_activity")
    if (
        not zero[leading].all()
        or not active.any()
        or int(np.flatnonzero(active)[0]) != candidate["leading"]
    ):
        reasons.append("first_trade_time")
    pdiff = m[PRICE].sub(bars[PRICE]).abs()
    pdiff = pdiff.gt(1e-6) | m[PRICE].isna()
    traded_diffs = pdiff.any(axis=1) & (active | p_active)
    later = pdiff.any(axis=1) & ~leading & ~p_active & ~active
    if traded_diffs.any():
        reasons.append("traded_minute_prices")
    if later.any():
        reasons.append("later_empty_minute_prices")
    # Before the opening trade, either a flat displayed quote or four blank prices describe no trade.
    early = m.loc[leading, PRICE]
    if not (early.isna().all(axis=1) | (early.notna().all(axis=1) & early.nunique(axis=1).eq(1))).all():
        reasons.append("inconsistent_empty_quotes")
    volume_diff = bars.volume.ne(m.volume)
    if volume_diff.any():
        reasons.append("minute_volume")
    basis = amount_basis(bars.amount, m.amount)
    if basis == "different":
        reasons.append("minute_amount")
    row.update(
        amount_basis=basis,
        first_display_panda=float(bars.open.iloc[0]),
        first_display_ifind=None if pd.isna(m.open.iloc[0]) else float(m.open.iloc[0]),
        leading_display_differences=int((pdiff.any(axis=1) & leading).sum()),
        price_difference_minutes=int(traded_diffs.sum()),
        volume_difference_minutes=int(volume_diff.sum()),
        raw_amount_difference_minutes=int(np.count_nonzero(cents(bars.amount) != cents(m.amount))),
        max_cumulative_amount_gap_cny=float(
            np.max(abs(np.cumsum(cents(bars.amount) - cents(m.amount)))) / 100
        ),
        ifind_daily_trades=float(n[0]),
        ifind_daily_amount=float(d.amt),
        ifind_daily_volume=float(d.volume),
        ifind_daily_ohlc={k: float(d[k]) for k in PRICE},
    )
    if traded_diffs.any():
        i = int(np.flatnonzero(traded_diffs)[0])
        row["first_trade_price_difference"] = dict(
            time=minute["time"][i], fields=pdiff.columns[pdiff.iloc[i]].tolist()
        )
    if active.any():
        traded = m.loc[active]
        tested = [traded.open.iloc[0], traded.high.max(), traded.low.min(), traded.close.iloc[-1]]
        if any(not np.isfinite(v) or abs(d[k] - v) > 1e-6 for k, v in zip(PRICE, tested)):
            reasons.append("ifind_minutes_vs_daily_ohlc")
    if any(abs(d[k] - candidate["daily_ohlc"][k]) > 1e-6 for k in PRICE):
        reasons.append("daily_ohlc")
    if d.volume != candidate["daily_shares"] or m.volume.sum() != d.volume:
        reasons.append("daily_volume")
    def panda_daily_matches(v):
        if basis == "cumulative_truncated_yuan":
            ordinary, independent = cents([v, d.amt])
            return ordinary == independent or ordinary == (independent // 100) * 100
        return same_daily_amount(d.amt, v)

    if not (panda_daily_matches(candidate["daily_amount"]) and panda_daily_matches(candidate["amount"])
            and same_daily_amount(d.amt, m.amount.sum())):
        reasons.append("daily_amount")
    if (
        n[0] != candidate["daily_trade_count"]
        or n[0] != candidate["trades"]
        or n[0] != bars.num_trades.sum()
    ):
        reasons.append("daily_trades")
    return row


def review(settings, publish=False):
    reader = PublicationReader(settings)
    audit, groups = scope(settings)
    days = []
    with duckdb.connect(config={"threads": 2}) as db:
        for g, candidates in groups:
            day = g["day"]
            codes = [c["stock_code"] for c in candidates]
            refs, tables = {}, {}
            for fn, body in queries(day, codes).items():
                refs[fn], data = receipt(settings, reader, day, fn, body)
                tables[fn] = day_tables(data, codes)
            m = reader.json(g["parent"])
            raw = raw_stocks(db, reader, m, "plain", codes)
            records = []
            for c in candidates:
                code = c["stock_code"]
                if raw[code][0] != c["raw"]:
                    raise ValueError("opening_candidate_raw_receipt_changed")
                records.append(
                    compare(day, c, raw[code][1], *(tables[fn].get(code) for fn in queries(day, codes)))
                )
            days.append(dict(day=day, parent=g["parent"], receipts=refs, records=records))
    rows = [r for g in days for r in g["records"]]
    passed = [r for r in rows if not r["reasons"]]
    stats = dict(
        checked=len(rows),
        passed=len(passed),
        held=len(rows) - len(passed),
        passed_dates=sum(any(not r["reasons"] for r in g["records"]) for g in days),
        passed_stocks=len({r["stock_code"] for r in passed}),
        amount_basis=dict(Counter(r["amount_basis"] for r in passed)),
        reasons=dict(Counter(k for r in rows for k in r["reasons"])),
    )
    result = dict(audit=audit, days=days, statistics=stats, verifier_sha256=sha256(Path(__file__)))
    print(stats, flush=True)
    if publish:
        ref = write_object(settings, settings.reports / KIND / "opening_review" / "ifind", result)
        print("REPORT", reader.file(ref), flush=True)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true")
    review(load_settings(), parser.parse_args().write)
