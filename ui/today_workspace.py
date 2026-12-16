"""The current publication, its first four ranks and direct links to the daily tasks."""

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
from quant_core.infra.publication import PublicationReader
from quant_core.stock_pools import MAIN
from quant_core.strategy_registry import (
    STATUS_LABELS,
    StrategySpec,
    ADMISSION_LABELS,
    load_strategies,
    partition_strategies,
)
from quant_core.workbench_api import workspace_health_summary
from ui.closing_selection import TIMING, closing_picks
from ui.forward_selection import show_finance_inputs
from ui.navigation import sync
from ui.report_layout import esc, facts, section
from ui.stock_notes import stock_html
from quant_core.workbench.reports import SOURCE_ERRORS, source_issue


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
    """Report date agreement, never infer completeness from a matching date."""
    datasets = (summary.get("registry") or {}).get("datasets") or {}
    labels = {"closing_daily": "日线", "opening_auction": "竞价", "minute_bars": "分钟"}
    labels.update({k: v for k, v in (("lhb", "龙虎榜"), ("ths_indices", "板块")) if k in datasets})
    dates = {k: v.get("latest_day") for k in labels if (v := datasets.get(k)) and v.get("available")}
    day = dates.get("closing_daily")
    missing = [label for key, label in labels.items() if not dates.get(key)]
    if day and not missing and set(dates.values()) == {day}:
        return f"{len(dates)} 类行情同日 · {day}", False
    notes = [f"日线 {day}"] if day else []
    if missing:
        notes.append("、".join(missing) + "未就绪")
    for key, date in dates.items():
        if date and date != day:
            state = "落后于日线" if day and date < day else ""
            notes.append(f"{labels[key]}{state} {date}")
    return " · ".join([*notes, "详见数据与运维"]), True


def resolve_selected_strategy(
    strategies: list[StrategySpec],
    selected_id: str | None,
) -> StrategySpec | None:
    """没有指定策略时停留在总览。"""
    if not selected_id:
        return None
    return next((s for s in strategies if s.id == selected_id), None)


def strategy_card_metrics(settings: Settings, spec: StrategySpec) -> dict[str, Any]:
    """只取一份发布，避免榜单、封存和报价来自不同日期。"""
    if spec.view_kind != "closing_picks":
        return {}
    archive = latest_closing_picks(settings, MAIN)
    if not archive:
        return {"盘后榜单状态": "尚未发布"}
    day = archive["as_of"]
    signal, review = read_closing_pick_day(settings, archive, day)
    freshness = publication_freshness(settings, latest_closing_quotes(settings), archive)
    return {
        "盘后榜单状态": "今日休市" if freshness["state"] == "holiday" else freshness["label"],
        "date": day,
        "timing": TIMING.get(signal.get("timing"), "封存时点待核"),
        "top": signal["top"][:4],
        "review": review,
        "alert": freshness["message"] if freshness["level"] in ("stale", "warning") else "",
    }


def _open_strategy(spec_id: str, panel: str | None = None) -> None:
    st.session_state["today_selected_strategy"] = spec_id
    if panel:
        # A rapid second visit can still see widgets from the previous detail page.
        st.session_state["closing_picks_panel"] = panel
        st.session_state["closing_picks_pool"] = MAIN
        st.session_state.pop("closing_picks_day_" + MAIN, None)
    sync("今日决策", strategy=spec_id, panel=panel)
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


def _closing_summary(data: dict[str, Any], status: str) -> None:
    if not data.get("date"):
        st.info(data["盘后榜单状态"])
        return
    if data["alert"]:
        st.warning(data["alert"])
    review = data["review"]
    price = "暂无昨日榜"
    quote = "—"
    tone = ""
    if review:
        intra = review["summary"]["intraday"]
        seal = "盘前留档" if review["sealed_before_open"] else "事后补算"
        price = f"{seal} · {intra['valid']}/{len(review['rows'])}"
        if intra["mean"] is not None:
            quote = f"{intra['mean']:+.2%}"
            tone = "up" if intra["mean"] > 0 else "down" if intra["mean"] < 0 else ""
    ranks = "".join(
        f'<li><b>{esc(r["rank"])}</b>{stock_html(r["stock_code"], stacked=True)}</li>' for r in data["top"]
    )
    st.html(
        '<div class="closing-brief"><div>'
        f'<div class="brief-date"><time>{esc(data["date"])}</time> 榜 · {esc(data["盘后榜单状态"])}</div>'
        f'<h1>{esc(status)}</h1><span>主板＋创业板 · {esc(data["timing"])}</span></div>'
        '<div class="prior-quote"><span>昨日榜前十 · 开盘至收盘</span>'
        f'<strong class="{tone}">{quote}</strong><span>{esc(price)}</span>'
        '<small>等权未扣费报价，非账户收益</small></div></div>'
        + (f'<ol class="front-ranks">{ranks}</ol>' if ranks else '<p>当日暂无有效排名</p>')
    )


def _strategy(settings: Settings, spec: StrategySpec) -> None:
    if spec.view_kind == "closing_picks":
        try:
            _closing_summary(strategy_card_metrics(settings, spec), spec.name.split("（")[0])
        except SOURCE_ERRORS as exc:
            st.warning("榜单待核 · " + source_issue(exc))
    else:
        section(spec.name, spec.cadence)
    automation = "自动排名" if spec.auto_run else "自动运行关闭"
    st.caption(f"{automation} · {ADMISSION_LABELS[spec.admission]}")
    with st.container(horizontal=True, gap="small", key=f"strategy_actions_{spec.id}"):
        action = "查看前十 →" if spec.view_kind == "closing_picks" else "进入策略详情 →"
        if st.button(action, key=f"open_strategy_{spec.id}", type="primary"):
            _open_strategy(spec.id, "今日前十" if spec.view_kind == "closing_picks" else None)
        if spec.view_kind == "closing_picks":
            for panel in ("我的持仓", "昨日收益"):
                if st.button(panel, key=f"open_{spec.id}_{panel}"):
                    _open_strategy(spec.id, panel)


def today_page(settings: Settings) -> None:
    strategies = load_strategies()
    selected = resolve_selected_strategy(strategies, st.session_state.get("today_selected_strategy"))
    if selected:
        with st.container(key="lab_breadcrumb", horizontal=True, gap="small", vertical_alignment="center"):
            if st.button("← 返回策略总览", key="today_back_overview"):
                st.session_state.pop("today_selected_strategy", None)
                sync("今日决策")
                st.rerun()
            if selected.view_kind == "closing_picks":
                section("低成交金额 · 盘后选股")
            else:
                st.write(selected.name)
        if selected.status != "active" or selected.admission == "blocked":
            st.warning(f"{STATUS_LABELS[selected.status]} · {ADMISSION_LABELS[selected.admission]}")
        _render_strategy_panel(settings, selected)
        with st.expander("策略说明"):
            st.write(selected.summary)
            st.caption(f"{selected.category} · {selected.cadence} · {selected.notes}")
        return

    try:
        line, has_gap = compact_data_status_line(workspace_health_summary(settings))
        if has_gap:
            st.warning(line)
    except SOURCE_ERRORS as exc:
        st.warning("基础数据待核 · " + source_issue(exc))
    groups = partition_strategies(strategies)
    if not groups["active"]:
        st.info("当前没有跟踪中的策略。")
    for spec in groups["active"]:
        _strategy(settings, spec)
    if groups["inactive"]:
        with st.expander(f"已暂停 · {len(groups['inactive'])}"):
            for spec in groups["inactive"]:
                if st.button(f"{spec.name} · 只读", key=f"open_strategy_{spec.id}"):
                    _open_strategy(spec.id)
