"""仓库与目录库健康巡检视图（仅挂载于「数据与运维」顶层工作区，避免与「今日决策」重复）。"""

from __future__ import annotations

import pandas as pd
import streamlit as st

from quant_core.config import Settings
from quant_core.workbench_api import workspace_health_summary
from ui.components import provenance_bar
from ui.report_layout import facts, section


def warehouse_health_view(settings: Settings) -> None:
    """在「数据与运维 → 仓库健康巡检」展示统一只读主注册表与目录库体量分布。"""
    section("仓库与目录库健康巡检", "统一只读主注册表 · 活跃域库与历史封存分布")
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
