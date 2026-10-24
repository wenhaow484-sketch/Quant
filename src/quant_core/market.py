"""QMT 已有 CSV 的字段标准化；保留未知单位和复权口径。"""

from pathlib import Path
import pandas as pd

from .dates import parse_dates
from .quality import DAILY_COLUMNS, profile_daily


def normalize_qmt_daily(raw: pd.DataFrame, *, adjustment: str = "unknown", volume_unit: str = "unknown") -> pd.DataFrame:
    if adjustment not in {"unknown", "none", "front", "back"}:
        raise ValueError("不支持的复权口径")
    if volume_unit not in {"unknown", "shares", "lots"}:
        raise ValueError("不支持的成交量单位")
    required = set(DAILY_COLUMNS) - {"trade_date"}
    if not required.issubset(raw) or "trade_time" not in raw:
        raise ValueError("QMT CSV 缺少必要字段或 trade_time")
    result = raw.copy()
    result["stock_code"] = result.stock_code.astype("string").str.strip().str.upper()
    valid_codes = result.stock_code.str.fullmatch(r"\d{6}\.(SH|SZ|BJ)", na=False)
    if not valid_codes.all():
        raise ValueError("证券代码必须为 000001.SZ / 600000.SH / 六位代码.BJ")
    result["trade_date"] = parse_dates(result.trade_time)
    for col in ["open", "high", "low", "close", "volume", "amount"]:
        result[col] = pd.to_numeric(result[col], errors="raise")
    result = result[DAILY_COLUMNS].sort_values(["stock_code", "trade_date"]).reset_index(drop=True)
    profile = profile_daily(result)
    if profile["duplicate_keys"] or any(profile["nulls"].values()) or profile["nonfinite_numeric"]:
        raise ValueError("存在重复主键、空字段或非有限数值，停止转换")
    if profile["bad_ohlc_rows"] or profile["negative_numeric_rows"]:
        raise ValueError("存在 OHLC 关系异常或负值，停止转换")
    # 零成交量/零价格可能与停牌有关，保留并报告，不自动删除记录。
    result["source"] = "qmt"
    result["price_adjustment"] = adjustment
    result["volume_unit"] = volume_unit
    result["amount_unit"] = "unknown"
    result["quality_status"] = "unverified"
    return result


def read_qmt_csv(path: Path, **kwargs) -> pd.DataFrame:
    raw = pd.read_csv(path, dtype={"stock_code": "string", "trade_time": "string"}, encoding="utf-8-sig")
    return normalize_qmt_daily(raw, **kwargs)
