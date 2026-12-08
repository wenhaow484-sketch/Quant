"""「今日决策」顶层工作区：多策略总览卡片导航（Master-Detail）与前瞻监控中心。

设计原则：
1. 默认首屏只展示「策略总览卡片列表」（按运行中 / 已暂停分层，不直接展开任何策略详情），
   点击具体策略卡片后才进入该策略的完整详情页，顶部带面包屑一键返回总览；
2. 顶部仅保留一行轻量数据就绪状态条，覆盖与缺口详情见「数据与运维」，消除重复入口；
3. 策略注册表由 `config/strategies_registry.json` 驱动，后续定型多个短线策略时按卡片网格平铺扩展。
"""

from __future__ import annotations

import json
from typing import Any

import streamlit as st

from quant_core.closing_freshness import publication_freshness
from quant_core.closing_selection import latest as latest_closing_picks
from quant_core.closing_selection import read_day as read_closing_pick_day
from quant_core.closing_update import latest as latest_closing_quotes
from quant_core.config import PROJECT_ROOT, Settings
from quant_core.forward_selection_campaign import status as forward_status
from quant_core.published_experiments import PublicationReader
from quant_core.stock_pools import MAIN
from quant_core.strategy_registry import (
    STATUS_LABELS,
    StrategySpec,
    load_strategies,
    partition_strategies,
)
from quant_core.workbench_api import workspace_health_summary
from ui.closing_selection import closing_picks
from ui.forward_selection import show_finance_inputs
from ui.report_layout import esc, facts, heading, section
from ui.report_sources import SOURCE_ERRORS, source_issue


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
    """生成「今日决策」顶部单行数据就绪摘要（覆盖详情见「数据与运维」）。"""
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
    line = "数据状态：" + " · ".join(parts) + "（覆盖详情见「数据与运维」）"
    return line, has_gap


def resolve_selected_strategy(
    strategies: list[StrategySpec],
    selected_id: str | None,
) -> StrategySpec | None:
    """根据当前选中的策略 ID 解析策略对象；未选择时返回 None，默认停留总览卡片页。"""
    if not selected_id:
        return None
    return next((s for s in strategies if s.id == selected_id), None)


def strategy_card_metrics(settings: Settings, spec: StrategySpec) -> list[tuple[str, str]]:
    """只读提取单个策略在总览卡片上的紧凑摘要指标，单卡损坏不影响其余卡片显示。"""
    try:
        if spec.view_kind == "closing_picks":
            archive = latest_closing_picks(settings, MAIN)
            if not archive:
                return [("最新榜单", "尚未发布"), ("昨日均值", "—")]
            day = str(archive["as_of"])
            signal, review = read_closing_pick_day(settings, archive, day)
            close = latest_closing_quotes(settings)
            freshness = publication_freshness(settings, close, archive)
            intra = (review or {}).get("summary", {}).get("intraday", {}).get("mean")
            intra_text = "暂无昨日榜" if intra is None else f"{float(intra):+.2%}"
            ranked = int(signal.get("ranked", 0) or 0)
            return [
                ("最新榜单日", day),
                ("昨日开盘至收盘", intra_text),
                ("可评分股数", f"{ranked:,} 只"),
                ("盘后榜单状态", freshness["label"]),
            ]
        if spec.view_kind == "forward_selection":
            metrics = summarize_forward_report(forward_status(settings))
            return [
                ("最近准时提交", str(metrics["latest_submitted"])),
                ("已到期交卷", f"{metrics['on_time']} / {metrics['due_days']} 日"),
                ("影子估值日", f"{metrics['shadow_days']} 日"),
                ("排期进度", f"共登记 {metrics['expected']} 日"),
            ]
    except SOURCE_ERRORS:
        return [("档案状态", "来源待核（点击进入查看详情）")]
    return [("节奏", spec.cadence or "—")]


def _open_strategy(spec_id: str) -> None:
    st.session_state["today_selected_strategy"] = spec_id
    st.query_params.from_dict({"page": "今日决策", "strategy": spec_id})
    st.rerun()


def _back_to_overview() -> None:
    st.session_state.pop("today_selected_strategy", None)
    st.query_params.from_dict({"page": "今日决策"})
    st.rerun()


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


def _render_strategy_card(settings: Settings, spec: StrategySpec, *, button_label: str) -> None:
    badge_cls = "pass" if spec.status == "active" else "miss"
    badge_text = STATUS_LABELS.get(spec.status, spec.status)
    metrics = strategy_card_metrics(settings, spec)
    metric_cells = "".join(
        f'<div><dt>{esc(label)}</dt><dd>{esc(val)}</dd></div>' for label, val in metrics
    )
    with st.container(key=f"strategy_card_{spec.id}"):
        st.html(
            f'<article class="strategy-card">'
            f'<header class="strategy-card-head">'
            f'<h3>{esc(spec.name)}</h3>'
            f'<span class="verdict {badge_cls}">{esc(badge_text)}</span>'
            f"</header>"
            f'<div class="strategy-card-meta">{esc(spec.category)} · {esc(spec.cadence)}</div>'
            f'<p class="strategy-card-summary">{esc(spec.summary)}</p>'
            f'<dl class="strategy-card-metrics">{metric_cells}</dl>'
            f"</article>"
        )
        if st.button(
            button_label,
            key=f"open_strategy_{spec.id}",
            type="primary" if spec.status == "active" else "secondary",
            width="stretch",
        ):
            _open_strategy(spec.id)


def _render_card_grid(settings: Settings, specs: list[StrategySpec], *, button_label: str) -> None:
    cols_per_row = 2
    for offset in range(0, len(specs), cols_per_row):
        row_items = specs[offset : offset + cols_per_row]
        cols = st.columns(cols_per_row, gap="medium")
        for col, spec in zip(cols, row_items):
            with col:
                _render_strategy_card(settings, spec, button_label=button_label)


def today_page(settings: Settings) -> None:
    """顶层工作区：今日决策（默认策略总览卡片，点击进入具体策略详情）。"""
    strategies = load_strategies()
    url_strategy = st.query_params.get("strategy")
    if url_strategy and "today_selected_strategy" not in st.session_state:
        st.session_state["today_selected_strategy"] = url_strategy

    selected = resolve_selected_strategy(strategies, st.session_state.get("today_selected_strategy"))
    if selected is not None:
        badge_cls = "pass" if selected.status == "active" else "miss"
        badge_text = STATUS_LABELS.get(selected.status, selected.status)
        with st.container(key="lab_breadcrumb", horizontal=True, gap="small", vertical_alignment="center"):
            if st.button("← 返回策略总览", key="today_back_overview"):
                _back_to_overview()
            st.html('<span class="crumb-sep" aria-hidden="true">›</span>', width="content")
            st.html(
                f'<strong>{esc(selected.name)}</strong> '
                f'<span class="verdict {badge_cls}">{esc(badge_text)}</span>',
                width="content",
            )
        if selected.notes:
            st.caption(f"{selected.category} · {selected.cadence} · {selected.notes}")
        _render_strategy_panel(settings, selected)
        return

    heading("今日决策", "多策略前瞻与影子账户监控总览，点击策略卡片进入完整详情。")
    try:
        status_line, has_gap = compact_data_status_line(workspace_health_summary(settings))
        if has_gap:
            st.warning(status_line)
        else:
            st.caption(status_line)
    except SOURCE_ERRORS as exc:
        st.warning("基础数据状态待核 · " + source_issue(exc))

    groups = partition_strategies(strategies)
    active = groups["active"]
    inactive = groups["inactive"]

    section("运行中策略", f"{len(active)} 个活跃 · 新增定型策略在 config/strategies_registry.json 登记后自动并列呈现")
    if not active:
        st.info("当前没有处于「运行中」的策略。请在「实验与回测」敲定策略后，于策略注册表中启用。")
    else:
        _render_card_grid(settings, active, button_label="进入策略详情 →")

    if inactive:
        with st.expander(
            f"已暂停 / 历史归档策略（{len(inactive)} 个，只读留档）",
            expanded=False,
            on_change="rerun",
            key="today_paused_strategies_open",
        ) as paused_box:
            if paused_box.open:
                _render_card_grid(settings, inactive, button_label="查看只读历史档案 →")
