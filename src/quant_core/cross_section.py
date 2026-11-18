"""Signal-day transforms shared by research fitting and factor diagnostics.

Missing factors never change the candidate universe. No target, maturity or
future observation is used to calculate a feature's cross section.
"""

import numpy as np
import pandas as pd


FEATURE_METHODS = ("raw", "mad_rank", "mad_zscore")
TARGET_METHODS = ("raw", "demean", "rank")
METHOD_VERSION = "cross-section-v1"


def transform_features(frame, factors, method="raw", mad_scale=5.0, missing_flags=False):
    """Use only same-day eligible candidates; preserve original rows and NaNs."""
    if method not in FEATURE_METHODS or not np.isfinite(mad_scale) or mad_scale <= 0:
        raise ValueError("截面处理方法或 MAD 倍数无效")
    result = frame.copy()
    names = list(factors)
    for factor in factors:
        values = frame[factor].astype(float)
        if np.isinf(values).any():
            raise ValueError("因子包含无限值：" + factor)
        if missing_flags:
            flag = factor + "__missing"
            if flag in frame:
                raise ValueError("缺失标志与已有列重名")
            result[flag] = values.isna().astype("float32")
            names.append(flag)
        if method == "raw":
            continue
        dates = frame.trade_date
        median = values.groupby(dates).transform("median")
        mad = (values - median).abs().groupby(dates).transform("median")
        # 1.4826 将 MAD 换成稳健标准差；MAD=0 时不把非恒定截面压成常数。
        radius = (mad * 1.4826 * mad_scale).where(mad.gt(0), np.inf)
        clipped = values.clip(lower=median - radius, upper=median + radius)
        if method == "mad_rank":
            ranks = clipped.groupby(dates).rank(method="average")
            count = clipped.groupby(dates).transform("count")
            result[factor] = (ranks - 0.5) / count
        else:
            mean = clipped.groupby(dates).transform("mean")
            std = clipped.groupby(dates).transform(lambda group: group.std(ddof=0))
            result[factor] = ((clipped - mean) / std.where(std.gt(0), 1.0)).where(values.notna())
    return result, names


def transform_target(mature_frame, method="raw"):
    """Call AFTER purging unrealized labels at the current fit cutoff.

    横截面排名/去均值只使用本次截止前已成熟的训练标签；原始收益列
    留给事后诊断，变换后的分位数不充当收益或账户盈亏。
    """
    if method not in TARGET_METHODS:
        raise ValueError("标签处理方法无效")
    values = mature_frame.target.astype(float)
    if not np.isfinite(values).all():
        raise ValueError("标签变换只能使用已成熟的有限值")
    if method == "raw":
        return values.copy()
    grouped = values.groupby(mature_frame.trade_date)
    if method == "demean":
        return values - grouped.transform("mean")
    return (grouped.rank(method="average") - 0.5) / grouped.transform("count")
