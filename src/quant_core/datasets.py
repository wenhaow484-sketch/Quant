"""快照清洗与按时间划分；预测候选不按未来标签有效性筛选。"""

import numpy as np
import pandas as pd

from .dates import parse_dates
from .factors import FEATURES


def prepare_snapshots(raw: pd.DataFrame) -> pd.DataFrame:
    required = set(FEATURES + ["date", "code", "entry_date", "exit_date", "future_return"])
    if not required.issubset(raw):
        raise ValueError(f"缺少快照字段: {sorted(required - set(raw.columns))}")
    data = raw.copy()
    for col in ["date", "entry_date", "exit_date"]:
        data[col] = parse_dates(data[col])
    data["code"] = data.code.astype("string").str.strip()
    if data.date.isna().any() or data.code.isna().any() or data.code.eq("").any():
        raise ValueError("快照主键存在空值")
    if data.duplicated(["date", "code"]).any():
        raise ValueError("快照股票日期主键重复")
    for col in FEATURES + ["future_return"]:
        data[col] = pd.to_numeric(data[col], errors="coerce").replace([np.inf, -np.inf], np.nan)
    data["feature_ok"] = data[FEATURES].notna().all(axis=1)
    data["label_ok"] = data.future_return.notna()
    if (data.label_ok & (data.entry_date.isna() | data.exit_date.isna())).any():
        raise ValueError("有效标签必须有进场和退出日期")
    if ((data.entry_date.notna() & (data.entry_date <= data.date)) | (data.exit_date.notna() & (data.exit_date <= data.date)) | (data.entry_date.notna() & data.exit_date.notna() & (data.exit_date <= data.entry_date))).any():
        raise ValueError("必须满足 date < entry_date < exit_date")
    return data.sort_values(["date", "code"]).reset_index(drop=True)


def split_snapshots(data: pd.DataFrame, train_end="2025-01-01", valid_end="2026-01-01"):
    train_end, valid_end = pd.Timestamp(train_end), pd.Timestamp(valid_end)
    if train_end >= valid_end:
        raise ValueError("train_end 必须早于 valid_end")
    train = data.loc[(data.date < train_end) & (data.exit_date < train_end) & data.feature_ok & data.label_ok].copy()
    # 验证候选只依据决策日已知信息；有无未来退出日不能决定是否入选。
    valid = data.loc[(data.date >= train_end) & (data.date < valid_end) & data.feature_ok].copy()
    test = data.loc[(data.date >= valid_end) & data.feature_ok].copy()
    # 评分时另用此掩码，防止使用跨越最终测试期的标签调参。
    valid["evaluation_label_ok"] = valid.label_ok & (valid.exit_date < valid_end)
    if train.empty or valid.empty:
        raise ValueError("训练集或验证候选为空")
    train["target"] = train.future_return - train.groupby("date").future_return.transform("mean")
    lower, upper = train.target.quantile([0.01, 0.99])
    train["target"] = train.target.clip(lower=lower, upper=upper)
    return train, valid, test
