"""轻量结构检查；通过这些检查不代表行情真实或适合历史回测。"""

import numpy as np
import pandas as pd


DAILY_COLUMNS = ["stock_code", "trade_date", "open", "high", "low", "close", "volume", "amount"]


def profile_daily(frame: pd.DataFrame) -> dict:
    missing = sorted(set(DAILY_COLUMNS) - set(frame.columns))
    if missing:
        raise ValueError(f"缺少字段: {missing}")
    numeric = frame[["open", "high", "low", "close", "volume", "amount"]].apply(pd.to_numeric, errors="coerce")
    bad_ohlc = (numeric.high < numeric[["open", "close", "low"]].max(axis=1)) | (numeric.low > numeric[["open", "close", "high"]].min(axis=1))
    ratio = (numeric.amount / numeric.volume / numeric.close).replace([np.inf, -np.inf], np.nan)
    median = ratio.median() if ratio.notna().any() else None
    return {
        "rows": len(frame), "stocks": int(frame.stock_code.nunique()),
        "duplicate_keys": int(frame.duplicated(["stock_code", "trade_date"]).sum()),
        "nulls": {c: int(frame[c].isna().sum()) for c in DAILY_COLUMNS},
        "nonfinite_numeric": int((~np.isfinite(numeric.to_numpy(dtype=float))).sum()),
        "bad_ohlc_rows": int(bad_ohlc.sum()),
        "negative_numeric_rows": int((numeric < 0).any(axis=1).sum()),
        "zero_price_rows": int((numeric[["open", "high", "low", "close"]] == 0).any(axis=1).sum()),
        "date_min": str(frame.trade_date.min()) if len(frame) else None,
        "date_max": str(frame.trade_date.max()) if len(frame) else None,
        "amount_volume_close_median": float(median) if median is not None else None,
        "trust_status": "unverified",
    }
