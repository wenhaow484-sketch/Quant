"""Reconcile published ordinary minute exceptions against traded OHLC and a separate daily trade count."""

from collections import Counter
from dataclasses import replace
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from .infra.hashing import sha256
from .minute_catalog import partitions
from .minute_job import END, START
from .minute_quality import SUSPENDED
from .minute_source import (DAILY_POST, DAILY_TRADE_COUNT_FIELDS, FIELDS, METHODS, PRICE,
                            MinuteProvider, cached_raw, parameters, save_response)
from .infra.publication import PublicationReader


def source_day(reader, part):
    """Review the original coverage again on replay, including cases now formally accepted."""
    current = reader.json(part["ref"])
    parent = current["inputs"].get("opening_review", {}).get("parent")
    return (parent, reader.json(parent)) if parent else (part["ref"], current)


def raw_stocks(db, reader, manifest, adjustment, codes):
    """Read each candidate only from its own dated, hashed successful batch."""
    day, method = manifest["trade_date"], METHODS[adjustment]
    result = {}
    for ref in manifest["inputs"]["raw"][adjustment]:
        receipt = reader.json(ref)
        symbols = receipt["params"]["symbol"]
        selected = sorted(set(symbols).intersection(codes))
        if not selected:
            continue
        if (receipt["method"] != method or receipt["params"] != parameters(method, symbols, day)
                or receipt["response"]["http_status"] != 200 or receipt.get("missing_fields")):
            raise ValueError("invalid_opening_review_receipt")
        reader.file(receipt["wire"])
        data = reader.file(receipt["data"])
        if not receipt["rows"]:
            continue
        cols = ",".join('"' + k + '"' for k in FIELDS)
        frame = db.execute(f"select {cols} from read_parquet(?) where symbol=any(?) order by symbol,datetime",
                           [str(data), selected]).df()
        for code, rows in frame.groupby("symbol", sort=False):
            if code in result:
                raise ValueError("duplicate_opening_review_membership")
            result[code] = (ref, rows.reset_index(drop=True))
    return result


def session(day):
    return pd.date_range(day + " 09:31", periods=120, freq="min").append(
        pd.date_range(day + " 13:01", periods=120, freq="min"))


def valid_clock(frame, grid, code):
    return (len(frame) == len(grid) and frame.symbol.eq(code).all()
            and list(frame.datetime) == list(grid.strftime("%Y-%m-%d %H:%M:%S"))
            and list(frame.minute) == list(grid.strftime("%H%M%S"))
            and frame.date.eq(grid[0].strftime("%Y%m%d")).all())


def inspect_stock(item, ordinary, post, grid):
    code = item["stock_code"]
    origin, bars = ordinary
    row = dict(stock_code=code, security_id=item["security_id"], raw=origin, reasons=[])
    reasons = row["reasons"]
    sizes = bars[["volume", "amount", "num_trades"]]
    if not valid_clock(bars, grid, code) or not np.isfinite(bars[PRICE + list(sizes)].to_numpy()).all():
        reasons.append("invalid_minutes")
        return row
    quiet = sizes.eq(0).all(axis=1)
    active = sizes.gt(0).all(axis=1)
    if (not (quiet | active).all() or not active.any()
            or not bars.num_trades.eq(np.trunc(bars.num_trades)).all()):
        reasons.append("inconsistent_activity")
        return row
    trades = bars.loc[active]
    first = int(trades.index[0])
    prices = [float(trades.open.iloc[0]), float(trades.high.max()), float(trades.low.min()),
              float(trades.close.iloc[-1])]
    row.update(leading=first, first_traded_at=str(trades.datetime.iloc[0]), first_bar_open=float(bars.open.iloc[0]),
               traded_ohlc=dict(zip(PRICE, prices)), daily_ohlc={p: float(item["ref_" + p]) for p in PRICE},
               shares=float(bars.volume.sum()), amount=float(bars.amount.sum()), trades=int(bars.num_trades.sum()),
               daily_shares=float(item["day_shares"]), daily_amount=float(item["day_cny"]))
    if first == 0:
        reasons.append("first_minute_traded")
    if first and not bars.loc[:first-1, PRICE].eq(bars.open.iloc[0]).all().all():
        reasons.append("leading_quotes_inconsistent")
    if any(abs(row["traded_ohlc"][k] - row["daily_ohlc"][k]) > 1e-6 for k in PRICE):
        reasons.append("traded_ohlc_difference")
    if not (item["units_verified"] and item["shares_verified"] and item["cny_verified"]
            and bars.volume.eq(np.trunc(bars.volume)).all() and abs(row["shares"] - row["daily_shares"]) <= 1e-6
            and abs(row["amount"] - row["daily_amount"]) <= 1):
        reasons.append("daily_quantity_difference")
    if not (item["direct_ok"] and item["session_ok"] and item["batch_ok"] and item["value_ok"]
            and not item["is_suspended"] and not item["identity_warning"]
            and item["n"] == item["n_times"] == 240 and not item["invalid_schema"] and not item["request_failed"]):
        reasons.append("original_source_quality")
    if post:
        ref, other = post
        row["post_minute_receipt"] = ref
        if valid_clock(other, grid, code):
            n = int((~bars.num_trades.eq(other.num_trades)).sum())
            row["post_count_different_minutes"] = n
            if n:
                reasons.append("post_minute_count_difference")
        else:
            reasons.append("invalid_post_comparison")
    return row


def census(settings):
    reader = PublicationReader(settings)
    parts = partitions(settings, START, END)
    if not parts:
        raise ValueError("no_published_minute_days")
    groups = []
    quiet_codes = set()
    with duckdb.connect(config={"threads": 2}) as db:
        for part in parts:
            day = part["day"]
            ref, m = source_day(reader, part)
            cov_path = str(reader.file(m["files"]["coverage"]))
            totals = dict(db.execute("select status,count(*) from read_parquet(?) where adjustment='plain' group by status",
                                     [cov_path]).fetchall())
            if totals != m["statistics"]["plain"]["coverage"]:
                raise ValueError("ordinary_coverage_totals_disagree")
            first = db.execute("""select stock_code from read_parquet(?) where bar_time=cast(? as timestamp)
                                and volume_native=0 and amount_native=0 and num_trades=0""",
                               [str(reader.file(m["files"]["plain"])), day + " 09:31:00"]).fetchall()
            quiet_codes.update(code for code, in first)
            items = db.execute("""select * from read_parquet(?) where adjustment='plain'
                               and status='daily_price_difference' order by stock_code""",[cov_path]).df().to_dict("records")
            group = dict(day=day, parent=ref, counts=totals, accepted_opened_quiet=len(first), candidates=[])
            if items:
                codes = {x["stock_code"] for x in items}
                ordinary = raw_stocks(db, reader, m, "plain", codes)
                post = raw_stocks(db, reader, m, "post", codes)
                if set(ordinary) != codes:
                    raise ValueError("missing_original_failed_prices")
                grid = session(day)
                for item in items:
                    code = item["stock_code"]
                    result = inspect_stock(item, ordinary[code], post.get(code), grid)
                    if result.get("leading", 0):
                        quiet_codes.add(code)
                    group["candidates"].append(result)
            groups.append(group)
    return dict(days=groups, original_source_rules="minute-ohlc-v1",
                quiet_opening_distinct_stocks=len(quiet_codes), rules_sha256=sha256(Path(__file__)))


def confirm_counts(settings, audit, *, fetch):
    """Use an independent end-of-day response for each positive candidate; a cached receipt is enough."""
    scoped = replace(settings, raw=settings.raw / "rechecks" / "opening-trades-v1")
    reader = PublicationReader(settings)
    provider = None
    try:
        for day in audit["days"]:
            candidates = {r["stock_code"]: r for r in day["candidates"] if not r["reasons"]}
            if not candidates:
                continue
            def args(codes):
                return parameters(DAILY_POST, sorted(codes), day["day"]) | {"fields": DAILY_TRADE_COUNT_FIELDS}
            batches = []
            pending = []
            for code in candidates:
                ref = cached_raw(scoped, DAILY_POST, args([code]))
                if ref:
                    batches.append(([code], ref))
                else:
                    pending.append(code)
            if pending:
                params = args(pending)
                ref = cached_raw(scoped, DAILY_POST, params)
                if ref is None and fetch:
                    if provider is None:
                        provider = MinuteProvider(settings)
                        provider.__enter__()
                    ref = save_response(scoped, provider, DAILY_POST, params)
                batches.append((pending, ref))
            for codes, ref in batches:
                counts = {}
                if ref:
                    receipt = reader.json(ref)
                    if receipt["params"] != args(codes) or receipt["method"] != DAILY_POST or receipt["response"]["http_status"] != 200:
                        raise ValueError("unexpected_daily_counts_response")
                    reader.file(receipt["wire"])
                    if not receipt["missing_fields"] and receipt["rows"]:
                        with duckdb.connect() as db:
                            rows = db.execute('select symbol,date,num_trades from read_parquet(?)',
                                              [str(reader.file(receipt["data"]))]).fetchall()
                        for code, stamp, count in rows:
                            if code not in codes or stamp != day["day"].replace("-", "") or code in counts:
                                raise ValueError("ambiguous_daily_trade_count")
                            counts[code] = count
                for code in codes:
                    row, count = candidates[code], counts.get(code)
                    row["daily_count_receipt"] = ref
                    if count is None or not np.isfinite(count) or count < 0 or count != int(count):
                        row["reasons"].append("daily_trade_count_unavailable")
                    else:
                        row["daily_trade_count"] = int(count)
                        if row["trades"] != count:
                            row["reasons"].append("daily_trade_count_difference")
    finally:
        if provider is not None:
            provider.__exit__(None, None, None)


def statistics(audit):
    days = audit["days"]
    rows = [r for d in days for r in d["candidates"]]
    good = [r for r in rows if not r["reasons"]]
    counts = sum((Counter(d["counts"]) for d in days), Counter())
    return dict(days=len(days), first=min(d["day"] for d in days), last=max(d["day"] for d in days),
                security_days=sum(counts.values()), original_accepted=counts["accepted"],
                suspended=sum(counts[k] for k in SUSPENDED), exceptions=len(rows),
                accepted_quiet=sum(d["accepted_opened_quiet"] for d in days),
                exception_quiet=sum(r.get("leading", 0)>0 for r in rows),
                quiet_stocks=audit["quiet_opening_distinct_stocks"], passed=len(good),
                passed_days=sum(any(not r["reasons"] for r in d["candidates"]) for d in days),
                passed_stocks=len({r["stock_code"] for r in good}), remaining=len(rows)-len(good),
                reason_counts=dict(Counter(reason for r in rows for reason in r["reasons"])))
