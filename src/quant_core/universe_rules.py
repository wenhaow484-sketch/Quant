"""统一可交易股票池过滤与盘后数据新鲜度检查（单一事实源）。

消除月度行情与盘后更新中 `entry_candidate` 同名异义（是否剔除 ST）导致的漏滤事故，
同时将次新股年龄、因果流动性底线与盘后新鲜度判断收口到 quant_core，避免 UI 或下游各写一套。
"""

from __future__ import annotations

from collections.abc import Sequence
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


def expected_latest_weekday_close(
    now: datetime | None = None,
    *,
    publish_cutoff: time = time(20, 30),
    calendar_days: Sequence[str] | None = None,
) -> date:
    """按北京时间推算最近一个应已完成盘后发布的交易日（优先使用正式交易日历，默认 20:30 切换）。"""
    current = (now or datetime.now(CHINA_TZ)).astimezone(CHINA_TZ)
    cutoff_day = current.date() if current.time() >= publish_cutoff else current.date() - timedelta(days=1)
    if calendar_days:
        parsed = sorted({date.fromisoformat(str(d)[:10]) for d in calendar_days})
        eligible = [d for d in parsed if d <= cutoff_day]
        if eligible:
            return eligible[-1]
    candidate = cutoff_day
    while candidate.weekday() >= 5:
        candidate -= timedelta(days=1)
    return candidate


def closing_freshness_status(
    quote_as_of: str | None,
    archive_as_of: str | None,
    *,
    now: datetime | None = None,
    max_weekday_lag: int = 1,
    publish_cutoff: time = time(20, 30),
    calendar_days: Sequence[str] | None = None,
) -> dict[str, Any]:
    """评估盘后收盘行情与选股榜单相对当前北京时间的新鲜度，防范定时任务静默断更并避免节假日/20:30前误报。

    返回 level: 'ok' | 'warning' | 'stale'，附带状态分类、交易日/工作日滞后数及中文说明。
    """
    current = (now or datetime.now(CHINA_TZ)).astimezone(CHINA_TZ)
    expected = expected_latest_weekday_close(
        current,
        publish_cutoff=publish_cutoff,
        calendar_days=calendar_days,
    )
    if not quote_as_of or not archive_as_of:
        return {
            "level": "stale",
            "state": "missing",
            "expected_weekday": expected.isoformat(),
            "weekday_lag": None,
            "message": "缺少盘后行情或选股榜单日期，禁止直接按历史榜单执行实操。",
        }
    if quote_as_of != archive_as_of:
        return {
            "level": "warning",
            "state": "misaligned",
            "expected_weekday": expected.isoformat(),
            "weekday_lag": None,
            "message": f"榜单已发布至 {archive_as_of}，最新收盘行情为 {quote_as_of}，两者日期尚未对齐。",
        }
    actual = date.fromisoformat(archive_as_of)
    if actual >= expected:
        if calendar_days:
            cal_set = {date.fromisoformat(str(d)[:10]) for d in calendar_days}
            today = current.date()
            if today in cal_set and actual < today and time(15, 0) <= current.time() < publish_cutoff:
                return {
                    "level": "ok",
                    "state": "pending_release",
                    "expected_weekday": expected.isoformat(),
                    "weekday_lag": 0,
                    "message": (
                        f"已更新至上一交易日 {archive_as_of}；今日（{today.isoformat()}）盘后任务计划于 "
                        f"{publish_cutoff.strftime('%H:%M')} 发布。"
                    ),
                }
            if today not in cal_set:
                return {
                    "level": "ok",
                    "state": "holiday",
                    "expected_weekday": expected.isoformat(),
                    "weekday_lag": 0,
                    "message": f"今日休市，数据已更新至最近交易日 {archive_as_of}。",
                }
        return {
            "level": "ok",
            "state": "up_to_date",
            "expected_weekday": expected.isoformat(),
            "weekday_lag": 0,
            "message": f"数据已更新至最近应发布收盘日 {archive_as_of}。",
        }

    if calendar_days:
        parsed = sorted({date.fromisoformat(str(d)[:10]) for d in calendar_days})
        lag = sum(1 for d in parsed if actual < d <= expected)
        unit = "交易日"
    else:
        lag = 0
        cursor = actual + timedelta(days=1)
        while cursor <= expected:
            if cursor.weekday() < 5:
                lag += 1
            cursor += timedelta(days=1)
        unit = "工作日"

    if lag > max_weekday_lag:
        return {
            "level": "stale",
            "state": "late",
            "expected_weekday": expected.isoformat(),
            "weekday_lag": lag,
            "message": (
                f"盘后行情与榜单均停留在 {archive_as_of}，距应发布日 {expected.isoformat()} "
                f"已滞后 {lag} 个{unit}（请先核查 {publish_cutoff.strftime('%H:%M')} 盘后定时任务是否失败）。"
            ),
        }
    return {
        "level": "warning",
        "state": "late",
        "expected_weekday": expected.isoformat(),
        "weekday_lag": lag,
        "message": (
            f"当前最新榜单为 {archive_as_of}，距应发布日 {expected.isoformat()} 滞后 {lag} 个{unit}，"
            f"请确认 {publish_cutoff.strftime('%H:%M')} 盘后更新任务是否已完成。"
        ),
    }
