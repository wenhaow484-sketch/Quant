"""工作台通用防误导与版本溯源组件（只读、零数据库/文件扫描耦合）。"""

from __future__ import annotations

import streamlit as st

from quant_core.research_stats import classify_capacity_realism

CAPACITY_LABELS = {
    "UNTRADABLE_QUOTE_ONLY": "不可交易纯报价模拟（容量严重超限）",
    "CAPACITY_CONSTRAINED": "受容量约束（需谨慎评估冲击成本）",
    "TRADABLE": "常规成交占比内",
    "NO_FILLS": "无模拟成交",
}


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
