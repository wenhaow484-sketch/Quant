"""「今日决策」顶层工作区：收口盘后选股、持仓核对、前瞻验证与仓库健康度总览。"""

from __future__ import annotations

import json
from typing import Any

import pandas as pd
import streamlit as st

from quant_core.config import PROJECT_ROOT, Settings
from quant_core.forward_selection_campaign import status as forward_status
from quant_core.lab_store import LabStore
from quant_core.published_experiments import PublicationReader
from quant_core.workbench_api import workspace_health_summary
from ui.closing_selection import closing_picks
from ui.components import provenance_bar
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


def _forward_overview(settings: Settings) -> None:
    section("前瞻验证与影子账户跟踪", "严格防前视实盘留档 · 盘前提交与开盘后估值核对")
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


def _warehouse_health(settings: Settings) -> None:
    section("仓库与目录库健康度总览", "统一只读主注册表 · 跨盘可移植性检查")
    summary = workspace_health_summary(settings)
    registry = summary["registry"]
    audit = registry.get("state_duckdb_audit") or {}
    datasets = registry.get("datasets") or {}
    v10 = summary.get("financial_canonical_v10") or {}
    provenance_bar(
        dataset=registry.get("kind", "warehouse_master_registry_v1"),
        as_of=registry.get("generated_at", "")[:19].replace("T", " ") + " UTC",
        mode="实时只读巡检",
    )

    active_dbs = audit.get("active_domains") or {}
    legacy_groups = audit.get("legacy_groups") or {}
    legacy_count = sum(int(g.get("count", 0)) for g in legacy_groups.values())
    facts(
        [
            ("活跃域目录库", f"{len(active_dbs)} 个"),
            ("历史封存月度/桥接库", f"{legacy_count:,} 个（总计 {audit.get('total_bytes', 0) / (1024**3):.2f} GiB）"),
            (
                "统一单层财务库 v10",
                f"已物化 {v10.get('month_count', 0)} 个月" if v10.get("materialized") else "未物化（自动回退四层补丁）",
            ),
            (
                "容量感知组合报告",
                summary["capacity_window"] if summary["has_capacity_study"] else "尚未发布",
            ),
        ]
    )

    ds_rows = []
    for name, meta in datasets.items():
        ds_rows.append(
            {
                "数据集": name,
                "状态": "可用" if meta.get("available") else "未就绪",
                "覆盖范围": (
                    f"{meta.get('first_day')} .. {meta.get('latest_day')} ({meta.get('sessions')} 日)"
                    if meta.get("sessions")
                    else str(meta.get("latest_version") or "—")
                ),
                "推荐唯一读入口": meta.get("reader", "—"),
            }
        )
    if ds_rows:
        st.dataframe(pd.DataFrame(ds_rows), hide_index=True, width="stretch")

    if active_dbs:
        db_rows = [
            {
                "活跃域": domain,
                "相对路径": info["relative_path"],
                "大小(MB)": round(info["size_bytes"] / (1024 * 1024), 2),
            }
            for domain, info in active_dbs.items()
        ]
        with st.expander("活跃域 DuckDB 与历史封存库体量分布"):
            st.dataframe(pd.DataFrame(db_rows), hide_index=True, width="stretch")
            if legacy_groups:
                leg_rows = [
                    {
                        "历史分组": group,
                        "文件数": g["count"],
                        "总大小(MB)": round(g["size_bytes"] / (1024 * 1024), 2),
                    }
                    for group, g in legacy_groups.items()
                ]
                st.dataframe(pd.DataFrame(leg_rows), hide_index=True, width="stretch")


def today_page(settings: Settings) -> None:
    """顶层工作区：今日决策（盘后选股、前瞻跟踪、仓库健康度）。"""
    heading("今日决策", "每日盘后选股与持仓核对、前瞻验证进度与数据新鲜度一站式视图。")
    store = LabStore(settings)
    views = ["盘后选股与持仓对照", "前瞻验证与影子跟踪", "数据与仓库健康总览"]
    with st.container(key="today_views"):
        view = select(
            store,
            "today",
            "domain",
            "今日决策视图",
            views,
            kind="radio",
            label_visibility="collapsed",
            force=st.session_state.pop("_today_view", None),
        )
    if view == "前瞻验证与影子跟踪":
        _forward_overview(settings)
        return
    if view == "数据与仓库健康总览":
        _warehouse_health(settings)
        return
    closing_picks(settings)
