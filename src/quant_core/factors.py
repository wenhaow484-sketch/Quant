"""从旧 notebook 提取的纯因子计算，无 API 与文件读写。"""

import numpy as np
import pandas as pd

FEATURES = ["ret5", "ret10", "ret20", "ret60", "ma5_ratio", "ma20_ratio", "volatility20", "volume_ratio", "money_ratio", "avg_money20"]


def build_features(stock_raw: pd.DataFrame, window: pd.DatetimeIndex):
    window = pd.DatetimeIndex(window)
    if window.has_duplicates or not window.is_monotonic_increasing or window.hasnans:
        raise ValueError("交易日历须按日期升序、无重复且无空值")
    columns = ["open", "close", "volume", "money", "is_open"]
    if stock_raw.empty:
        aligned = pd.DataFrame(index=window, columns=columns, dtype=float)
    else:
        if not set(columns + ["date"]).issubset(stock_raw):
            raise ValueError("行情缺少因子计算字段")
        if stock_raw.date.duplicated().any():
            raise ValueError("单股行情日期重复，禁止静默保留最后一行")
        aligned = stock_raw.sort_values("date").set_index("date").reindex(window).copy()
    for col in columns:
        aligned[col] = pd.to_numeric(aligned[col], errors="coerce")
    tradable = (aligned.is_open == 1) & (aligned.volume > 0) & (aligned.open > 0) & (aligned.close > 0)
    close, volume, money = (aligned[col].where(tradable) for col in ["close", "volume", "money"])
    result = pd.DataFrame(index=window)
    # 使用截至 t 日收盘的信息，最早 t+1 执行；不前填停牌价格或未来数据。
    for days in [5, 10, 20, 60]:
        result[f"ret{days}"] = close.pct_change(days, fill_method=None)
    for days in [5, 20]:
        result[f"ma{days}_ratio"] = close / close.rolling(days).mean() - 1
    result["volatility20"] = close.pct_change(fill_method=None).rolling(20).std()
    result["volume_ratio"] = volume.rolling(5).mean() / volume.rolling(20).mean()
    result["money_ratio"] = money.rolling(5).mean() / money.rolling(20).mean()
    result["avg_money20"] = money.rolling(20).mean()
    return aligned, result.replace([np.inf, -np.inf], np.nan), tradable
