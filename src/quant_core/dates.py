"""解析已知供应商日期格式，不猜测毫秒时间戳或时区。"""

import pandas as pd


def parse_dates(series: pd.Series, *, errors: str = "raise") -> pd.Series:
    if errors not in {"raise", "coerce"}:
        raise ValueError("errors 只支持 raise/coerce")
    text = series.astype("string").str.strip().str.replace(r"\.0$", "", regex=True)
    compact = text.str.extract(r"^(\d{8})(?:\d{6})?$", expand=False)
    iso = text.str.extract(r"^(\d{4}-\d{2}-\d{2})(?:[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?)?$", expand=False)
    result = pd.to_datetime(compact, format="%Y%m%d", errors="coerce")
    result = result.fillna(pd.to_datetime(iso, format="%Y-%m-%d", errors="coerce"))
    invalid = text.notna() & text.ne("") & result.isna()
    if errors == "raise" and invalid.any():
        raise ValueError(f"无法解析日期: {text[invalid].head(3).tolist()}")
    return result
