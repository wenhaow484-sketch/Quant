"""「今日决策」顶层工作区：统一多策略前瞻与影子账户监控中心。

设计原则：
1. 将「盘后选股」与各类「前瞻验证/影子账户」收口至同一策略注册表（`config/strategies_registry.json`），
   按 `运行中 / 已暂停 / 历史归档` 分层展示，支持后续无缝挂载多个已定型短线策略；
2. 顶部仅保留一行轻量数据就绪状态条，完整仓库健康巡检统一收口至顶层「数据与运维」，消除重复入口。
"""

from __future__ import annotations

import json
from typing import Any

import pandas as pd
import streamlit as st

from quant_core.config import PROJECT_ROOT, Settings
from quant_core.forward_selection_campaign import status as forward_status
from quant_core.lab_store import LabStore
from quant_core.published_experiments import PublicationReader
from quant_core.strategy_registry import (
    STATUS_LABELS,
    StrategySpec,
    load_strategies,
    partition_strategies,
    strategy_table_rows,
)
from quant_core.workbench_api import workspace_health_summary
from ui.closing_selection import closing_picks
from ui.forward_selection import show_finance_inputs
from ui.report_layout import facts, heading, section
from ui.report_sources import SOURCE_ERRORS, source_issue
from ui.view_state import select


def summarize_forward_report(report: dict[str, Any]) -> dict[str, Any]:
    """按实际状态拆分前瞻留档统计，严禁将未来待到期计划日展示为已提交实绩。"""
    days_raw = report.get("days")
    days: list[dict[str, Any]] = [d for d in days_raw if isinstance(d, dict)] if isinstance(days_raw, list) else []
    registered_days = [d for d in days if d.get("scope", "registered") == "registered"]
    pool = registered_days if registered_days else days

    submitted = [str(d["signal"]) for d in pool if d.get("state") == "on_time" and d.get("signal")]
    missing_list = [str(d["signal"]) for d in pool if d.get("state") == "missing" and d.get("signal")]
    pending_list = [
        str(d["signal"])
        for d in pool
        if d.get("state") in ("pending", "source_gap", "inputs_ready") and d.get("signal")
    ]
    counts_raw = report.get("counts")
    counts: dict[str, Any] = counts_raw if isinstance(counts_raw, dict) else {}
    on_time_count = int(counts.get("on_time", len(submitted)))
    missing_count = int(counts.get("missing", len(missing_list)))
    due_days = on_time_count + missing_count
    expected = int(report.get("expected", len(pool)) or len(pool))
    shadow_raw = report.get("shadow")
    shadow: dict[str, Any] = shadow_raw if isinstance(shadow_raw, dict) else {}
    return {
        "latest_submitted": submitted[-1] if submitted else "暂无",
        "next_planned": pending_list[0] if pending_list else "无待到期计划",
        "on_time": on_time_count,
        "missing": missing_count,
        "due_days": due_days,
        "pending_days": len(pending_list),
        "expected": expected,
        "shadow_days": int(shadow.get("days", 0) or 0),
    }


def compact_data_status_line(summary: dict[str, Any]) -> tuple[str, bool]:
    """生成「今日决策」顶部单行数据就绪摘要（完整巡检统一在「数据与运维」）。"""
    reg_raw = summary.get("registry")
    registry: dict[str, Any] = reg_raw if isinstance(reg_raw, dict) else {}
    ds_raw = registry.get("datasets")
    datasets: dict[str, Any] = ds_raw if isinstance(ds_raw, dict) else {}
    closing = datasets.get("closing_daily") or {}
    auction = datasets.get("opening_auction") or {}
    minute = datasets.get("minute_bars") or {}

    parts: list[str] = []
    has_gap = False
    if closing.get("available"):
        parts.append(f"盘后收盘 {closing.get('latest_day')}")
    else:
        parts.append("盘后收盘未就绪")
        has_gap = True
    if auction.get("available"):
        parts.append(f"开盘竞价 {auction.get('latest_day')}（{auction.get('sessions', 0):,}日）")
    else:
        parts.append("开盘竞价未就绪")
        has_gap = True
    if minute.get("available"):
        parts.append(f"1分钟 {minute.get('latest_day')}（{minute.get('sessions', 0):,}日）")
    line = "数据状态：" + " · ".join(parts) + "（完整巡检见顶层「数据与运维」）"
    return line, has_gap


def _forward_overview(settings: Settings) -> None:
    section("五因子前瞻与影子账户历史留档", "已暂停 · 仅作只读历史证据留存")
    try:
        report = forward_status(settings)
    except SOURCE_ERRORS as exc:
        st.warning("前瞻验证档案待核 · " + source_issue(exc))
        return

    metrics = summarize_forward_report(report)
    due_label = (
        f"{metrics['on_time']} / {metrics['due_days']} 日（总登记 {metrics['expected']} 日）"
        if int(str(metrics["due_days"])) > 0
        else f"0 / 0 日（总登记 {metrics['expected']} 日）"
    )
    facts(
        [
            ("最近准时提交信号日", str(metrics["latest_submitted"])),
            ("下一待到期计划信号", str(metrics["next_planned"])),
            ("已到期按时交卷", due_label),
            ("到期缺失", f"{metrics['missing']} 日"),
            ("影子结算估值日", f"{metrics['shadow_days']} 日"),
        ]
    )

    try:
        release_path = PROJECT_ROOT / "config/selection_release_v1.json"
        if release_path.is_file():
            release = json.loads(release_path.read_text(encoding="utf-8"))
            deployment = release.get("deployment")
            if deployment:
                show_finance_inputs(PublicationReader(settings), deployment)
    except (OSError, ValueError, KeyError) as exc:
        st.warning("前瞻明细加载待核 · " + source_issue(exc))


def _render_strategy_panel(settings: Settings, spec: StrategySpec) -> None:
    if spec.view_kind == "closing_picks":
        closing_picks(settings)
    elif spec.view_kind == "forward_selection":
        _forward_overview(settings)
    else:
        st.info(f"策略「{spec.name}」已登记（状态：{STATUS_LABELS.get(spec.status, spec.status)}），等待接入专属视图。")


def today_page(settings: Settings) -> None:
    """顶层工作区：今日决策（统一多策略前瞻与影子账户监控中心）。"""
    heading("今日决策", "统一监控所有已定型策略的每日信号、持仓核对与前瞻表现（未定型策略默认暂停折叠）。")

    try:
        status_line, has_gap = compact_data_status_line(workspace_health_summary(settings))
        if has_gap:
            st.warning(status_line)
        else:
            st.caption(status_line)
    except SOURCE_ERRORS as exc:
        st.warning("基础数据状态待核 · " + source_issue(exc))

    strategies = load_strategies()
    groups = partition_strategies(strategies)
    active = groups["active"]
    inactive = groups["inactive"]

    section("运行中策略", f"{len(active)} 个活跃 · 新增定型策略统一在 config/strategies_registry.json 登记")
    if not active:
        st.info("当前没有处于「运行中」的策略。请在「实验与回测」敲定策略后，在策略注册表中启用前瞻跟踪。")
    elif len(active) == 1:
        chosen = active[0]
        st.caption(f"当前运行：**{chosen.name}** · {chosen.category} · {chosen.cadence}")
        _render_strategy_panel(settings, chosen)
    else:
        st.dataframe(pd.DataFrame(strategy_table_rows(active)), hide_index=True, width="stretch")
        store = LabStore(settings)
        labels = {s.id: s.name for s in active}
        with st.container(key="today_views"):
            selected_id = select(
                store,
                "today",
                "active_strategy",
                "切换运行中策略",
                list(labels),
                labeler=labels.get,
                kind="radio",
                label_visibility="collapsed",
                force=st.session_state.pop("_today_strategy", None),
            )
        chosen = next(s for s in active if s.id == selected_id)
        _render_strategy_panel(settings, chosen)

    if inactive:
        with st.expander(f"已暂停 / 历史归档策略（{len(inactive)} 个，只读留档）", expanded=False):
            st.dataframe(pd.DataFrame(strategy_table_rows(inactive)), hide_index=True, width="stretch")
            for spec in inactive:
                if st.checkbox(f"展开只读档案：{spec.name}", value=False, key=f"inactive_view_{spec.id}"):
                    _render_strategy_panel(settings, spec)
