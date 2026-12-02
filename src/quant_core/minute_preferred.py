"""Use frozen iFinD quote observations with the original PandaData minute trade counts."""

import numpy as np
import pandas as pd

from .minute_opening import session, valid_clock
from .minute_source import PRICE


PREFERRED = "ifind_quotes_panda_trades"
QUOTE_FIELDS = [*PRICE, "volume", "amount"]
SOURCE_COLUMNS = ("quote_source", "num_trades_source", "num_trades_timing_diff")


def quote_tables(reader, group):
    receipt = reader.json(group["receipts"]["high_frequency"])
    query = receipt["query"]
    day = group["day"]
    codes = {r["stock_code"] for r in group["records"]}
    result = receipt["result"]
    if (receipt["endpoint"] != "high_frequency" or result["errorcode"] != 0
            or query["starttime"] != day + " 09:31:00" or query["endtime"] != day + " 15:00:00"
            or query["functionpara"] != dict(Interval="1", Fill="Original", CPS="no", Timeformat="BeiJingTime")
            or query["indicators"].split(",") != QUOTE_FIELDS or set(query["codes"].split(",")) != codes):
        raise ValueError("unexpected_frozen_ifind_minute_request")
    tables = result["tables"]
    by_code = {t["thscode"]: t for t in tables}
    if len(by_code) != len(tables) or set(by_code) != codes:
        raise ValueError("unexpected_frozen_ifind_minute_membership")
    return by_code


def preferred_bars(day, row, raw, table):
    grid = session(day)
    code = row["stock_code"]
    if (not valid_clock(raw, grid, code) or table["thscode"] != code
            or table["time"] != grid.strftime("%Y-%m-%d %H:%M").tolist()):
        raise ValueError("mixed_minute_keys_do_not_match")
    quotes = pd.DataFrame(table["table"], dtype=float)[QUOTE_FIELDS]
    counts = raw.num_trades.to_numpy()
    volume, amount = quotes.volume, quotes.amount
    active = volume.gt(0)
    if (len(quotes) != len(grid) or not np.isfinite(quotes.to_numpy()).all()
            or not np.isfinite(counts).all() or (counts < 0).any() or (counts != np.trunc(counts)).any()
            or (volume < 0).any() or (volume != np.trunc(volume)).any() or (amount < 0).any()
            or not active.any() or not active.equals(amount.gt(0))
            or (quotes.low <= 0).any() or (quotes.low > quotes[["open","close"]].min(axis=1)).any()
            or (quotes.high < quotes[["open","close"]].max(axis=1)).any()):
        raise ValueError("invalid_mixed_source_observations")
    traded = quotes.loc[active]
    ohlc = [traded.open.iloc[0], traded.high.max(), traded.low.min(), traded.close.iloc[-1]]
    if (not np.allclose(ohlc, [row["ifind_daily_ohlc"][p] for p in PRICE], rtol=0, atol=1e-6)
            or volume.sum() != row["ifind_daily_volume"] or abs(amount.sum() - row["ifind_daily_amount"]) > 1
            or counts.sum() != row["ifind_daily_trades"] or counts.sum() != row["daily_trades"]):
        raise ValueError("mixed_minutes_do_not_reconcile_to_daily_evidence")
    out = raw.reset_index(drop=True).copy()
    out[QUOTE_FIELDS] = quotes.to_numpy()
    out["quote_source"] = "iFinD"
    out["num_trades_source"] = "PandaData"
    out["num_trades_timing_diff"] = volume.to_numpy() != raw.volume.to_numpy()
    if int(out.num_trades_timing_diff.sum()) != row["volume_difference_minutes"]:
        raise ValueError("minute_timing_flags_differ_from_frozen_comparison")
    return out
