"""统一可交易股票池过滤与盘后数据新鲜度检查（单一事实源）。

消除月度行情与盘后更新中 `entry_candidate` 同名异义（是否剔除 ST）导致的漏滤事故，
同时将次新股年龄、因果流动性底线与盘后新鲜度判断收口到 quant_core，避免 UI 或下游各写一套。
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from .closing_freshness import (
    CHINA_TZ as CHINA_TZ,
    closing_freshness_status as closing_freshness_status,
    expected_latest_weekday_close as expected_latest_weekday_close,
)
from .research_dataset import is_shsz_ashare


@dataclass(frozen=True)
class UniverseFilterConfig:
    """可交易候选池的显式因果约束。"""

    exclude_st: bool = True
    exclude_suspended: bool = True
    require_verified_identity: bool = True
    require_verified_units: bool = True
    require_normal_trade_status: bool = True
    min_listed_sessions: int = 60
    min_avg_amount_20d_cny: float | None = None
    min_amount_quantile: float | None = None
    shsz_only: bool = True


def _required_columns(cfg: UniverseFilterConfig) -> list[str]:
    required: list[str] = []
    if cfg.shsz_only:
        required.append("stock_code")
    if cfg.exclude_st:
        required.append("is_st")
    if cfg.exclude_suspended:
        required.append("is_suspended")
    if cfg.require_verified_identity:
        required.append("identity_warning")
    if cfg.require_verified_units:
        required.append("units_verified")
    if cfg.require_normal_trade_status:
        required.append("trade_status_native")
    if cfg.min_listed_sessions > 0:
        required.append("listed_sessions")
    if cfg.min_avg_amount_20d_cny is not None or cfg.min_amount_quantile is not None:
        required.append("avg_amount_20d_cny")
    return required


def eligible_universe(
    frame: pd.DataFrame,
    config: UniverseFilterConfig | None = None,
) -> pd.Series:
    """按统一因果规则返回逐行布尔掩码，禁止静默放行缺列或未知状态。

    关键防错规则：
    1. 严格校验每个已启用过滤条件所需的列存在，缺列直接抛出 ValueError（绝不静默跳过检查）。
    2. 不信任上游同名列 `entry_candidate` 是否已剔除 ST，显式核查 `is_st == False`。
    3. 缺失/未知（NaN）一律视为 False，符合“未知不等于正常”的数据契约。
    4. 若 `min_listed_sessions > 0`，要求提供 `listed_sessions` 列并自动剔除次新股。
    5. 若启用绝对或分位流动性底线，要求提供 `avg_amount_20d_cny` 列。
    """
    cfg = config or UniverseFilterConfig()
    missing_cols = [col for col in _required_columns(cfg) if col not in frame.columns]
    if missing_cols:
        raise ValueError(f"eligible_universe 缺少已启用过滤条件所需的列: {missing_cols}")

    mask = pd.Series(True, index=frame.index, dtype=bool)
    if frame.empty:
        return mask

    if cfg.shsz_only:
        mask &= frame["stock_code"].map(lambda c: bool(is_shsz_ashare(c))).astype(bool)
    if "entry_candidate" in frame.columns:
        mask &= frame["entry_candidate"].eq(True).fillna(False).astype(bool)
    if cfg.exclude_st:
        mask &= frame["is_st"].eq(False).fillna(False).astype(bool)
    if cfg.exclude_suspended:
        mask &= frame["is_suspended"].eq(False).fillna(False).astype(bool)
    if cfg.require_verified_identity:
        mask &= frame["identity_warning"].eq(False).fillna(False).astype(bool)
    if cfg.require_verified_units:
        mask &= frame["units_verified"].eq(True).fillna(False).astype(bool)
    if cfg.require_normal_trade_status:
        mask &= frame["trade_status_native"].astype(str).eq("0").fillna(False).astype(bool)
    if cfg.min_listed_sessions > 0:
        listed = pd.to_numeric(frame["listed_sessions"], errors="coerce")
        mask &= listed.ge(cfg.min_listed_sessions).fillna(False).astype(bool)
    if cfg.min_avg_amount_20d_cny is not None:
        amt = pd.to_numeric(frame["avg_amount_20d_cny"], errors="coerce")
        mask &= amt.ge(cfg.min_avg_amount_20d_cny).fillna(False).astype(bool)
    if cfg.min_amount_quantile is not None:
        if not 0.0 <= cfg.min_amount_quantile < 1.0:
            raise ValueError("min_amount_quantile 必须位于 [0, 1) 区间")
        amt = pd.to_numeric(frame["avg_amount_20d_cny"], errors="coerce")
        if "trade_date" in frame.columns:
            cutoffs = amt.where(mask).groupby(frame["trade_date"]).transform(
                lambda s: s.quantile(cfg.min_amount_quantile)
            )
        else:
            cutoff_val = amt.where(mask).quantile(cfg.min_amount_quantile)
            cutoffs = pd.Series(cutoff_val, index=frame.index)
        mask &= amt.ge(cutoffs).fillna(False).astype(bool)
    return mask
