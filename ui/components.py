"""工作台通用防误导、版本溯源与基础标签组件（只读、零数据库/文件扫描耦合）。"""

from __future__ import annotations

import re

import streamlit as st

from quant_core.research_stats import classify_capacity_realism

_STOCK_CODE_RE = re.compile(r"[0-9]{6}\.(?:SH|SZ|BJ)")

ORDER_STATUS_LABELS: dict[str, str] = {
    "observed": "可观察",
    "valid": "有效",
    "simulated": "已模拟成交",
    "unknown": "未知",
    "calendar_right_boundary": "未来交易日不足",
    "missing_selected_month_context": "缺少后续月份数据",
    "entry_suspended": "计划入场日停牌",
    "planned_exit_suspended": "计划退出日停牌",
    "suspended": "停牌",
    "at_or_near_down_limit": "触及或接近跌停",
    "at_or_near_up_limit": "触及或接近涨停",
    "confirmed_delisted_recovery_unknown": "确认摘牌 · 回收未知",
    "missing_quote": "缺少报价",
    "delisted": "终止上市",
    "delisting": "终止上市",
    "listed": "上市",
    "listing": "上市",
    "missing_entry_price": "缺少入场价格",
    "missing_exit_price": "缺少退出价格",
    "ok_post_open_price_return": "价格收益可观察",
    "delisted_by_planned_exit": "计划退出前已摘牌",
    "historical_identity_conflict": "历史证券身份冲突",
    "unknown_window_status": "观察窗状态未知",
    "historical_membership_gap": "历史候选池记录有缺口",
    "missing_or_invalid_open_post": "后复权开盘价缺失或无效",
    "unverified_open_post": "后复权开盘价尚未核验",
    "unverified_open_post_bridge": "跨月后复权衔接尚未核验",
    "missing_membership_or_bar": "缺少候选记录或行情",
    "identity_conflict": "证券身份冲突",
    "unknown_suspension": "停牌状态未知",
    "unverified_trade_status": "交易状态未核验",
    "st_or_unknown_at_entry": "入场时为ST或状态未知",
    "missing_or_unverified_open": "开盘价缺失或未核验",
    "unknown_limit": "涨跌停价未知",
    "buy_cap": "超过买入价格上限",
    "slot_occupied": "开盘前剩余名额不足",
    "missing_prior_close_or_lot_budget": "缺少前收盘价或整手预算不足",
    "unverified_or_zero_day_volume": "日成交量未核验或为零",
    "already_held_at_order_time": "下单时已持有",
    "unverified_equivalent_units": "等价股数尚未核验",
    "daily_volume_sanity_veto": "超过日成交量约束",
    "auction_unverified_or_no_trade": "开盘竞价未核准或无成交",
    "auction_capacity_zero": "竞价可用容量不足一手",
    "auction_capacity_below_lot": "竞价可用容量不足整手",
    "open_limit_up": "开盘触及涨停（保守不成交）",
    "open_limit_down": "开盘触及跌停（保守不成交）",
    "one_word_limit_up": "一字涨停无法买入",
    "one_word_limit_down": "一字跌停无法卖出",
    "buy_cap_exceeded": "高于设定买入价上限",
}

_VALUE_TABLES: dict[str, dict[str, str]] = {
    "status": ORDER_STATUS_LABELS,
    "official_status": ORDER_STATUS_LABELS,
    "first_sell_block": ORDER_STATUS_LABELS,
    "label_open_post_status_20": ORDER_STATUS_LABELS,
    "event": ORDER_STATUS_LABELS,
    "side": {"buy": "买入", "sell": "卖出"},
    "board": {"STAR": "科创板", "ChiNext": "创业板", "SH_main": "沪市主板", "SZ_main": "深市主板"},
}

CAPACITY_LABELS = {
    "UNTRADABLE_QUOTE_ONLY": "不可交易纯报价模拟（容量严重超限）",
    "CAPACITY_CONSTRAINED": "受容量约束（需谨慎评估冲击成本）",
    "TRADABLE": "常规成交占比内",
    "NO_FILLS": "无模拟成交",
}


def stock_code(value: str) -> str:
    """规范化并校验标准证券代码（如 600519.SH），取代旧版 ui.data.stock_code。"""
    normalized = str(value).strip().upper()
    if not _STOCK_CODE_RE.fullmatch(normalized):
        raise ValueError("请输入完整证券代码，例如 600811.SH")
    return normalized


def value_label(column: str, value: object) -> object:
    """将订单状态或枚举码映射为可读中文标签，取代旧版 ui.presentation.value_label。"""
    if isinstance(value, str):
        return _VALUE_TABLES.get(column, {}).get(value, value)
    return value


def provenance_bar(
    *,
    dataset: str,
    as_of: str | None = None,
    generated_at: str | None = None,
    sha256: str | None = None,
    mode: str = "绑定发布",
) -> None:
    """在页面顶部统一展示数据版本、截止日、生成时间与 SHA-256 前缀，确保页面数字可追溯。"""
    parts = [f"来源 `{dataset}`", f"模式：{mode}"]
    if as_of:
        parts.append(f"数据截止：{as_of}")
    if generated_at:
        parts.append(f"生成：{generated_at}")
    if sha256:
        parts.append(f"SHA：`{sha256[:12]}`")
    st.caption(" · ".join(parts))


def capacity_risk_banner(
    *,
    total_fills: int,
    large_fills: int,
    over_day_fills: int,
    stale_at_end: float = 0.0,
    end_equity: float = 0.0,
    in_sample_note: str | None = None,
    has_benchmark: bool = False,
) -> str:
    """在首屏以不可折叠形式强制呈现容量瓶颈、陈旧估值、基准缺失与样本内警示。"""
    realism = classify_capacity_realism(
        total_fills=total_fills,
        fills_over_1pct_day=large_fills,
        fills_over_100pct_day=over_day_fills,
    )
    notes: list[str] = []
    if total_fills > 0:
        pct_large = large_fills / total_fills
        notes.append(
            f"容量评级：**{CAPACITY_LABELS[realism]}**（{large_fills:,}/{total_fills:,} 笔"
            f" [{pct_large:.1%}] 超全天成交量 1%，其中 {over_day_fills:,} 笔超全天 100% 成交量，日线开盘价不能证明竞价容量）"
        )
    if stale_at_end > 0 and end_equity > 0:
        notes.append(
            f"期末含陈旧/停牌滞后估值 {stale_at_end:,.0f} 元（占期末权益 {stale_at_end / end_equity:.1%}），"
            f"置零压力净值为 {max(0.0, end_equity - stale_at_end):,.0f} 元"
        )
    if in_sample_note:
        notes.append(f"样本边界：{in_sample_note}")
    if not has_benchmark:
        notes.append("基准提示：本页净值曲线未叠加沪深300/中证1000/全A等权基准，请勿将绝对报价收益等同于超额 Alpha")

    message = "；".join(notes) + "。"
    if realism == "UNTRADABLE_QUOTE_ONLY" or (end_equity > 0 and stale_at_end / end_equity >= 0.1):
        st.warning(message)
    else:
        st.info(message)
    return realism


def research_evidence(*, version, sample, capacity, benchmark, mode="历史研究"):
    """Keep the qualification of a result in the same visual block as its value."""
    from html import escape
    fields = [("数据与版本",version),("样本边界",sample),("成交容量",capacity),("对照基准",benchmark)]
    cells = "".join(
        f"<div><dt>{label}</dt><dd>{escape(str(value or '证据待核'))}</dd></div>"
        for label,value in fields
    )
    st.html(f'<section class="research-evidence" aria-label="研究证据">'
            f'<strong>{escape(str(mode))}</strong><dl>{cells}</dl></section>')
