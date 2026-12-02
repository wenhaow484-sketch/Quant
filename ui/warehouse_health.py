"""「数据与运维」默认首页：底层原始数据资产全景、交互式字段字典（来自 schemas.py）与目录库体量巡检。"""

from __future__ import annotations

from typing import Any

import pandas as pd
import streamlit as st

from quant_core.config import Settings
from quant_core.schemas import SCHEMAS
from quant_core.workbench_api import auction_partition_summary, workspace_health_summary
from ui.components import provenance_bar
from ui.data_ops_charts import (
    CHART_CONFIG,
    build_asset_timeline_figure,
    build_storage_distribution_figure,
)
from ui.report_layout import facts, section

DOMAIN_LABELS: dict[str, str] = {
    "historical_daily": "历史日线行情与标签（整月归档）",
    "closing_daily": "盘后日线与估值（当月逐日增量）",
    "opening_auction": "开盘集合竞价（09:25）",
    "minute_bars": "1 分钟行情（普通/后复权）",
    "lhb": "龙虎榜（事件与席位）",
    "financial_pit": "PIT 财务与估值特征（主区）",
    "early_financial": "早期财务三表底稿与市值（历史回补）",
}


def dataset_overview_rows(datasets: dict[str, dict[str, Any]]) -> list[dict[str, str]]:
    """将 dataset_inventory() 格式化为清晰无歧义的资产覆盖表行（区分全历史整月归档与当月逐日增量）。"""
    hist_latest = (datasets.get("historical_daily") or {}).get("latest_month")
    rows: list[dict[str, str]] = []
    for name, meta in datasets.items():
        if name == "historical_daily" and meta.get("months"):
            core_m = int(meta.get("core_months") or meta["months"])
            extra = f"，含预热共 {core_m} 月" if core_m > int(meta["months"]) else ""
            coverage_text = f"{meta.get('first_month')} .. {meta.get('latest_month')}（{int(meta['months']):,} 月{extra}）"
        elif name == "closing_daily" and meta.get("sessions"):
            tail = f"，接续 {hist_latest} 整月归档" if hist_latest else ""
            coverage_text = f"{meta.get('first_day')} .. {meta.get('latest_day')}（{int(meta['sessions']):,} 日{tail}）"
        elif meta.get("sessions"):
            coverage_text = f"{meta.get('first_day')} .. {meta.get('latest_day')}（{int(meta['sessions']):,} 日）"
        elif meta.get("months"):
            ver = f" · {meta['latest_version']}" if meta.get("latest_version") else ""
            coverage_text = f"{meta.get('first_month')} .. {meta.get('latest_month')}（{int(meta['months']):,} 月{ver}）"
        else:
            coverage_text = str(meta.get("latest_version") or "—")
        rows.append(
            {
                "数据域": DOMAIN_LABELS.get(name, name),
                "状态": "可用" if meta.get("available") else "未就绪",
                "覆盖范围": coverage_text,
                "唯一推荐读入口": str(meta.get("reader") or "—"),
            }
        )
    return rows


def schema_catalog_rows(table_name: str, *, query: str = "") -> list[dict[str, str]]:
    """从单一事实源 quant_core.schemas 提取指定逻辑表的字段明细（可按关键字筛选）。"""
    schema = SCHEMAS[table_name]
    needle = query.strip().casefold()
    rows: list[dict[str, str]] = []
    for col in schema.columns:
        enum_text = " / ".join(col.allowed_values) if col.allowed_values else "—"
        if needle and needle not in col.name.casefold() and needle not in col.duckdb_type.casefold() and needle not in enum_text.casefold():
            continue
        rows.append(
            {
                "字段名": col.name,
                "DuckDB 类型": col.duckdb_type,
                "可为空": "是" if col.nullable else "否（必填）",
                "合法枚举 / 约束": enum_text,
            }
        )
    return rows


def data_assets_overview(settings: Settings) -> None:
    """在「数据与运维」首屏展示全部原始数据资产覆盖、交互式字段字典与目录库健康巡检。"""
    h_left, h_right = st.columns([5.2, 1.0], vertical_alignment="bottom")
    with h_left:
        section("底层数据资产全景", "原始行情、开盘竞价、1 分钟线、龙虎榜与 PIT 财务覆盖总览")
    force_refresh = h_right.button("刷新巡检", key="data_ops_refresh_health", width="stretch")
    summary = workspace_health_summary(settings, force_refresh=force_refresh)
    registry = summary["registry"]
    audit = registry.get("state_duckdb_audit") or {}
    datasets = registry.get("datasets") or {}
    v10 = summary.get("financial_canonical_v10") or {}
    auction_stat = auction_partition_summary(settings)

    provenance_bar(
        dataset=registry.get("kind", "warehouse_master_registry_v1"),
        as_of=registry.get("generated_at", "")[:19].replace("T", " ") + " UTC",
        mode="实时只读巡检",
    )

    active_dbs = audit.get("active_domains") or {}
    legacy_groups = audit.get("legacy_groups") or {}
    legacy_count = sum(int(g.get("count", 0)) for g in legacy_groups.values())
    auc_totals = auction_stat.get("totals") or {}
    auc_verified = int(auc_totals.get("verified_traded", 0)) + int(auc_totals.get("verified_no_trade", 0))
    auc_flagged = int(auc_totals.get("flagged", 0))
    hist_meta = datasets.get("historical_daily") or {}
    closing_meta = datasets.get("closing_daily") or {}
    if hist_meta.get("months"):
        daily_summary = (
            f"{hist_meta.get('first_month')}..{hist_meta.get('latest_month')}（{int(hist_meta['months']):,} 月）"
            + (f" + 增量 {int(closing_meta['sessions'])} 日" if closing_meta.get("sessions") else "")
        )
    else:
        daily_summary = f"仅增量 {int(closing_meta.get('sessions', 0))} 日"
    facts(
        [
            ("日线行情全历史", daily_summary),
            ("开盘竞价独立核准", f"{auc_verified:,} 行（标缺/停牌 {auc_flagged:,}）" if auction_stat.get("available") else "未建库"),
            ("1 分钟行情已发布", f"{(datasets.get('minute_bars') or {}).get('sessions', 0):,} 日"),
            ("龙虎榜已登记", f"{(datasets.get('lhb') or {}).get('sessions', 0):,} 日"),
            (
                "单层财务库 v10",
                f"已物化 {v10.get('month_count', 0)} 月" if v10.get("materialized") else "未物化（自动走四层链）",
            ),
        ]
    )

    timeline_fig = build_asset_timeline_figure(datasets)
    storage_fig = build_storage_distribution_figure(audit)
    if timeline_fig is not None and storage_fig is not None:
        chart_left, chart_right = st.columns([1.65, 1.0], gap="medium")
        chart_left.plotly_chart(timeline_fig, width="stretch", config=CHART_CONFIG)
        chart_right.plotly_chart(storage_fig, width="stretch", config=CHART_CONFIG)
    elif timeline_fig is not None:
        st.plotly_chart(timeline_fig, width="stretch", config=CHART_CONFIG)
    elif storage_fig is not None:
        st.plotly_chart(storage_fig, width="stretch", config=CHART_CONFIG)

    ds_rows = dataset_overview_rows(datasets)
    if ds_rows:
        st.dataframe(pd.DataFrame(ds_rows), hide_index=True, width="stretch")

    section("核心数据表结构与字段字典", "直接读取代码单一事实源 quant_core.schemas（零文档漂移）")
    table_names = list(SCHEMAS)
    c1, c2 = st.columns([1.4, 1.2])
    selected_table = c1.selectbox(
        "选择逻辑表",
        table_names,
        format_func=lambda k: f"{k}（{SCHEMAS[k].domain} · {len(SCHEMAS[k].columns)} 列）",
        key="data_ops_schema_table",
    )
    field_query = c2.text_input("按字段名或类型筛选", placeholder="例如 auction、volume、st", key="data_ops_schema_query")
    schema = SCHEMAS[selected_table]
    st.caption(
        f"**说明**：{schema.description} · **主键**：`{', '.join(schema.primary_key)}` · **时点口径**：{schema.pit_clock}"
    )
    col_rows = schema_catalog_rows(selected_table, query=field_query)
    if col_rows:
        st.dataframe(pd.DataFrame(col_rows), hide_index=True, width="stretch")
    else:
        st.info("没有匹配的字段。")

    if active_dbs:
        db_rows = [
            {
                "活跃域": domain,
                "相对路径": info["relative_path"],
                "大小(MB)": round(info["size_bytes"] / (1024 * 1024), 2),
            }
            for domain, info in active_dbs.items()
        ]
        with st.expander(
            f"目录库体量与历史封存分布（活跃 {len(active_dbs)} 个 / 历史封存 {legacy_count:,} 个 · 总计 {audit.get('total_bytes', 0) / (1024**3):.2f} GiB）",
            expanded=False,
        ):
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


# 保持旧名称兼容导出
warehouse_health_view = data_assets_overview
