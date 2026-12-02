"""Reconstruct the eight outstanding price differences from the frozen minute, daily and snapshot receipts."""

import argparse
from collections import Counter
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from dispute_snapshots import WINDOWS, load
from ifind_compare import amount_basis, cents, compare, day_tables
from ifind_data import COUNT, scope
from quant_core.config import load_settings
from quant_core.lake import sha256
from quant_core.market_factor_store import write_object
from quant_core.minute_opening import raw_stocks, session, valid_clock
from quant_core.minute_source import KIND, PRICE as PRICE_FIELDS
from quant_core.published_experiments import PublicationReader


PARENT = "71efce06f0dfab34acef87eb68a3c722daf3523b0f4c9c13f7b97c9296a681cf"
PARENT_REF = dict(path=f"reports/{KIND}/opening_review/ifind/publications/{PARENT}.json", sha256=PARENT)
SNAPSHOT_BASIS = "snapshot_cumulative_within_half_yuan"


def snapshot_data(settings, reader, day, code):
    frames, receipts = [], []
    for window in WINDOWS:
        if window[0] != day or code not in window[1].split(","):
            continue
        ref, response = load(settings, reader, window)
        (table,) = [t for t in response["tables"] if t["thscode"] == code]
        f = pd.DataFrame(table["table"], index=pd.DatetimeIndex(table["time"]))
        if f.empty or not f.index.is_monotonic_increasing or set(f.index.strftime("%Y-%m-%d")) != {day}:
            raise ValueError("unexpected_snapshot_clock")
        frames.append(f)
        receipts.append(ref)
    if not frames:
        return None, receipts
    ticks = pd.concat(frames).sort_index()
    if ticks.isna().any().any() or (ticks.groupby(level=0).nunique() > 1).any().any():
        raise ValueError("conflicting_or_missing_snapshots")
    ticks = ticks[~ticks.index.duplicated()]
    if (ticks[["volume", "amount"]].diff().dropna() < 0).any().any():
        raise ValueError("non_monotonic_snapshot_totals")
    return ticks, receipts


def quotes(row):
    return [float(row[k]) for k in PRICE_FIELDS]


def aggregate(frame):
    active = frame[frame.volume > 0]
    return [
        float(active.open.iloc[0]),
        float(active.high.max()),
        float(active.low.min()),
        float(active.close.iloc[-1]),
    ]


def snapshot_at(ticks, end):
    if ticks is None:
        return None
    # HH:MM labels end the interval; the last label also includes the 15:00 closing auction.
    side = "right" if end.strftime("%H:%M") == "15:00" else "left"
    pos = ticks.index.searchsorted(end, side=side) - 1
    if pos < 0:
        return None
    row = ticks.iloc[pos]
    return dict(
        time=str(ticks.index[pos]),
        ohlc=[float(row[k]) for k in ("open", "high", "low", "latest")],
        volume=int(row.volume),
        amount=float(row.amount),
    )


def check_full_snapshot_amount(p, ticks):
    """Test all cumulative minute amounts against the snapshots, including the closing auction."""
    if ticks is None or ticks.empty or ticks.index[-1].strftime("%H:%M") < "15:00":
        return None
    pv, pa = p.volume.cumsum().to_numpy(), cents(p.amount).cumsum()
    observed = []
    for i, stamp in enumerate(p.index):
        point = snapshot_at(ticks, stamp)
        if point is None:
            if pv[i] != 0:
                return None
            observed.append(0.0)
        elif point["volume"] == pv[i]:
            observed.append(point["amount"])
        else:
            return None
    exact = cents(observed)
    if np.any(pa % 100) or np.any(abs(pa - exact) > 50) or pa[-1] != exact[-1]:
        return None
    diff = pa - exact
    return dict(
        points=len(pa),
        within_half_yuan=int((abs(diff) <= 50).sum()),
        ties_below=int((diff == -50).sum()),
        ties_above=int((diff == 50).sum()),
        max_gap_cents=int(abs(diff).max()),
        day_snapshot_cny=float(observed[-1]),
        last_volume=int(pv[-1]),
    )


def inspect(day, case, candidate, raw, minute, daily, counts, ticks):
    code = case["stock_code"]
    grid = session(day)
    if not valid_clock(raw, grid, code) or compare(day, candidate, raw, minute, daily, counts) != case:
        raise ValueError("archived_disagreement_does_not_reproduce")
    p = raw.copy()
    p.index = grid
    h = pd.DataFrame(minute["table"], index=grid)
    pdaily = [float(candidate["daily_ohlc"][k]) for k in PRICE_FIELDS]
    hdaily = [float(daily["table"][k][0]) for k in PRICE_FIELDS]
    norm = amount_basis(p.amount, h.amount)
    active = (p.volume > 0) | (h.volume > 0)
    diff = (p[PRICE_FIELDS] - h[PRICE_FIELDS]).abs().gt(1e-6)
    traded_diff = diff.any(axis=1) & active
    pv, hv = p.volume.cumsum(), h.volume.cumsum()
    pc, hc = cents(p.amount).cumsum(), cents(h.amount).cumsum()
    if pdaily != hdaily or aggregate(p) != pdaily or not traded_diff.any():
        raise ValueError("source_daily_or_traded_evidence_changed")
    first_trade = int(np.flatnonzero(active)[0])
    first_price = int(np.flatnonzero(traded_diff)[0])
    rows, boundary = [], []
    for i, stamp in enumerate(grid):
        a, b = p.iloc[i], h.iloc[i]
        fields = [k for k in PRICE_FIELDS if diff.iloc[i][k]]
        rows.append(
            dict(
                time=stamp.strftime("%H:%M"),
                panda=quotes(a),
                ifind=quotes(b),
                panda_volume=int(a.volume),
                ifind_volume=int(b.volume),
                panda_amount=float(a.amount),
                ifind_amount=float(b.amount),
                panda_trades=int(a.num_trades),
                differing_prices=fields,
                both_empty=bool(not active.iloc[i]),
                cumulative_amount_gap_cents=int(pc[i] - hc[i]),
            )
        )
        if pv.iloc[i] != hv.iloc[i]:
            point = snapshot_at(ticks, stamp)
            fresh = point and pd.Timedelta(0) <= stamp - pd.Timestamp(point["time"]) <= pd.Timedelta(
                minutes=1
            )
            supports = bool(
                fresh and point["volume"] == hv.iloc[i] and abs(point["amount"] - hc[i] / 100) <= 0.51
            )
            boundary.append(
                dict(
                    time=rows[-1]["time"],
                    panda_cumulative=int(pv.iloc[i]),
                    ifind_cumulative=int(hv.iloc[i]),
                    snapshot=point if fresh else None,
                    supports_ifind=supports,
                )
            )
    open_snap = snapshot_at(ticks, grid[first_trade])
    seen_open = bool(
        open_snap
        and pd.Timedelta(0) <= grid[first_trade] - pd.Timestamp(open_snap["time"]) < pd.Timedelta(minutes=1)
        and open_snap["volume"] == pv.iloc[first_trade]
        and abs(open_snap["amount"] - pc[first_trade] / 100) <= 0.5
        and open_snap["ohlc"] == quotes(p.iloc[first_trade])
        and quotes(p.iloc[first_trade])[0] == pdaily[0]
    )
    amount_check = None
    p_day, h_day = candidate["daily_amount"], float(daily["table"]["amt"][0])
    if norm == "different" and seen_open and not boundary:
        amount_check = check_full_snapshot_amount(p, ticks)
    cash_basis = SNAPSHOT_BASIS if amount_check else norm
    price_alone_at_open = int(traded_diff.sum()) == 1 and first_trade == first_price
    permitted = {"traded_minute_prices", "ifind_minutes_vs_daily_ohlc", "minute_amount", "daily_amount"}
    can_publish = (
        seen_open
        and price_alone_at_open
        and not boundary
        and set(case["reasons"]) <= permitted
        and cash_basis != "different"
        and p_day == h_day == pc[-1] / 100
        and pdaily == hdaily
        and p.num_trades.sum() == counts["table"][COUNT][0] == candidate["daily_trade_count"]
    )
    if can_publish:
        decision = "accepted_open_snapshot"
    elif boundary and all(v["supports_ifind"] for v in boundary):
        decision = "withheld_snapshot_timing"
    else:
        decision = "withheld_timing_unresolved"

    def first_time(mask):
        locations = np.flatnonzero(mask)
        return rows[int(locations[0])]["time"] if len(locations) else None

    return dict(
        day=day,
        stock_code=code,
        security_id=case["security_id"],
        decision=decision,
        raw=case["raw"],
        post_receipt=candidate.get("post_minute_receipt"),
        daily_count_receipt=candidate["daily_count_receipt"],
        panda_daily=pdaily,
        ifind_daily=hdaily,
        panda_aggregate=aggregate(p),
        ifind_aggregate=aggregate(h),
        panda_daily_amount=float(p_day),
        ifind_daily_amount=h_day,
        panda_minutes_amount=pc[-1].item() / 100,
        ifind_minutes_amount=hc[-1].item() / 100,
        day_shares=int(pv.iloc[-1]),
        day_trades=int(case["daily_trades"]),
        first_display_difference=first_time(diff.any(axis=1)),
        first_price=rows[first_price],
        first_quantity_difference=first_time(p.volume != h.volume),
        first_raw_amount_difference=first_time(cents(p.amount) != cents(h.amount)),
        first_substantive_difference=first_time(traded_diff | (p.volume != h.volume) | (abs(pc - hc) > 50)),
        traded_price_minutes=int(traded_diff.sum()),
        quantity_minutes=int((p.volume != h.volume).sum()),
        amount_basis=cash_basis,
        full_day_snapshot_amount=amount_check,
        opening_snapshot=open_snap if seen_open else None,
        boundaries=boundary,
        bars=rows,
    )


def review(settings):
    reader = PublicationReader(settings)
    previous = reader.json(PARENT_REF)
    comparison = reader.json(previous["comparison"])
    audit_ref, groups = scope(settings)
    if comparison["audit"] != audit_ref:
        raise ValueError("unexpected_original_audit")
    candidates = {(g["day"], r["stock_code"]): r for g, items in groups for r in items}
    cases = []
    with duckdb.connect(config={"threads": 1}) as db:
        for g in comparison["days"]:
            held = [r for r in g["records"] if r["reasons"]]
            if not held:
                continue
            day = g["day"]
            base = reader.json(g["parent"])
            codes = {r["stock_code"] for r in held}
            raw = raw_stocks(db, reader, base, "plain", codes)
            all_codes = {r["stock_code"] for r in g["records"]}
            tables = {
                fn: day_tables(reader.json(ref)["result"], all_codes) for fn, ref in g["receipts"].items()
            }
            for r in held:
                code = r["stock_code"]
                if raw[code][0] != r["raw"]:
                    raise ValueError("wrong_ordinary_receipt")
                ticks, refs = snapshot_data(settings, reader, day, code)
                result = inspect(
                    day,
                    r,
                    candidates[day, code],
                    raw[code][1],
                    tables["high_frequency"][code],
                    tables["history_data"][code],
                    tables["basic_data_service"][code],
                    ticks,
                )
                cases.append(
                    result | dict(base=g["parent"], ifind_receipts=g["receipts"], snapshot_receipts=refs)
                )
    if len(cases) != previous["statistics"]["held"] or len(
        {(c["day"], c["stock_code"]) for c in cases}
    ) != len(cases):
        raise ValueError("wrong_dispute_scope")
    return dict(
        previous=PARENT_REF,
        comparison=previous["comparison"],
        audit=audit_ref,
        decisions=dict(Counter(c["decision"] for c in cases)),
        cases=cases,
        verifier_sha256=sha256(Path(__file__)),
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--write", action="store_true")
    settings = load_settings()
    args = p.parse_args()
    result = review(settings)
    print(result["decisions"])
    for c in result["cases"]:
        print(
            c["day"], c["stock_code"], c["first_price"]["time"], c["decision"], c["full_day_snapshot_amount"]
        )
    if args.write:
        root = settings.reports / KIND / "opening_review" / "ifind" / "disputes"
        print(write_object(settings, root, result))
