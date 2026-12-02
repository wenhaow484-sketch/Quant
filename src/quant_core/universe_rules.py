"""统一可交易股票池过滤与盘后数据新鲜度检查（单一事实源）。

消除月度行情与盘后更新中 `entry_candidate` 同名异义（是否剔除 ST）导致的漏滤事故，
同时将次新股年龄、因果流动性底线与盘后新鲜度判断收口到 quant_core，避免 UI 或下游各写一套。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

import pandas as pd

from .research_dataset import is_shsz_ashare

CHINA_TZ = timezone(timedelta(hours=8))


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


def eligible_universe(
    frame: pd.DataFrame,
    config: UniverseFilterConfig | None = None,
) -> pd.Series:
    """按统一因果规则返回逐行布尔掩码，禁止静默放行未知状态或缺失项。

    关键防错规则：
    1. 不信任上游同名列 `entry_candidate` 是否已剔除 ST，显式核查 `is_st == False`。
    2. 缺失/未知（NaN）一律视为 False，符合“未知不等于正常”的数据契约。
    3. 若提供 `listed_sessions` 列且 `min_listed_sessions > 0`，自动剔除次新股。
    4. 若提供 `avg_amount_20d_cny` 列，支持按绝对成交额底线或横截面分位剔除枯竭微盘股。
    """
    cfg = config or UniverseFilterConfig()
    mask = pd.Series(True, index=frame.index, dtype=bool)
    if frame.empty:
        return mask

    if cfg.shsz_only and "stock_code" in frame.columns:
        mask &= frame["stock_code"].map(lambda c: bool(is_shsz_ashare(c))).astype(bool)
    if "entry_candidate" in frame.columns:
        mask &= frame["entry_candidate"].eq(True).fillna(False).astype(bool)
    if cfg.exclude_st and "is_st" in frame.columns:
        mask &= frame["is_st"].eq(False).fillna(False).astype(bool)
    if cfg.exclude_suspended and "is_suspended" in frame.columns:
        mask &= frame["is_suspended"].eq(False).fillna(False).astype(bool)
    if cfg.require_verified_identity and "identity_warning" in frame.columns:
        mask &= frame["identity_warning"].eq(False).fillna(False).astype(bool)
    if cfg.require_verified_units and "units_verified" in frame.columns:
        mask &= frame["units_verified"].eq(True).fillna(False).astype(bool)
    if cfg.require_normal_trade_status and "trade_status_native" in frame.columns:
        mask &= frame["trade_status_native"].astype(str).eq("0").fillna(False).astype(bool)
    if cfg.min_listed_sessions > 0 and "listed_sessions" in frame.columns:
        listed = pd.to_numeric(frame["listed_sessions"], errors="coerce")
        mask &= listed.ge(cfg.min_listed_sessions).fillna(False).astype(bool)
    if cfg.min_avg_amount_20d_cny is not None:
        if "avg_amount_20d_cny" not in frame.columns:
            raise ValueError("启用绝对成交额底线需要提供 avg_amount_20d_cny 列")
        amt = pd.to_numeric(frame["avg_amount_20d_cny"], errors="coerce")
        mask &= amt.ge(cfg.min_avg_amount_20d_cny).fillna(False).astype(bool)
    if cfg.min_amount_quantile is not None:
        if not 0.0 <= cfg.min_amount_quantile < 1.0:
            raise ValueError("min_amount_quantile 必须位于 [0, 1) 区间")
        if "avg_amount_20d_cny" not in frame.columns:
            raise ValueError("启用分位流动性底线需要提供 avg_amount_20d_cny 列")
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


def expected_latest_weekday_close(now: datetime | None = None) -> date:
    """按北京时间推算理论上最近一个应已收盘的工作日（保守下界，不依赖外网日历）。"""
    current = (now or datetime.now(CHINA_TZ)).astimezone(CHINA_TZ)
    candidate = current.date() if current.time() >= time(15, 30) else current.date() - timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate -= timedelta(days=1)
    return candidate


def closing_freshness_status(
    quote_as_of: str | None,
    archive_as_of: str | None,
    *,
    now: datetime | None = None,
    max_weekday_lag: int = 1,
) -> dict[str, Any]:
    """评估盘后收盘行情与选股榜单相对当前北京时间的新鲜度，防范定时任务静默断更。

    返回 level: 'ok' | 'warning' | 'stale'，附带具体中文提示与滞后工作日估算。
    """
    expected = expected_latest_weekday_close(now)
    if not quote_as_of or not archive_as_of:
        return {
            "level": "stale",
            "expected_weekday": expected.isoformat(),
            "weekday_lag": None,
            "message": "缺少盘后行情或选股榜单日期，禁止直接按历史榜单执行实操。",
        }
    if quote_as_of != archive_as_of:
        return {
            "level": "warning",
            "expected_weekday": expected.isoformat(),
            "weekday_lag": None,
            "message": f"榜单已发布至 {archive_as_of}，最新收盘行情为 {quote_as_of}，两者日期尚未对齐。",
        }
    actual = date.fromisoformat(archive_as_of)
    if actual >= expected:
        return {
            "level": "ok",
            "expected_weekday": expected.isoformat(),
            "weekday_lag": 0,
            "message": f"数据已更新至最近收盘工作日 {archive_as_of}。",
        }
    lag = 0
    cursor = actual + timedelta(days=1)
    while cursor <= expected:
        if cursor.weekday() < 5:
            lag += 1
        cursor += timedelta(days=1)
    if lag > max_weekday_lag:
        return {
            "level": "stale",
            "expected_weekday": expected.isoformat(),
            "weekday_lag": lag,
            "message": (
                f"盘后行情与榜单均停留在 {archive_as_of}，距理论最近收盘工作日 {expected.isoformat()} "
                f"已滞后 {lag} 个工作日（若非长假，请先核查 20:30 盘后定时任务是否失败）。"
            ),
        }
    return {
        "level": "warning",
        "expected_weekday": expected.isoformat(),
        "weekday_lag": lag,
        "message": (
            f"当前最新榜单为 {archive_as_of}，若今日（{expected.isoformat()}）为正常交易日且已过 20:30，"
            "请确认盘后更新任务是否已完成。"
        ),
    }
