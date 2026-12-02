"""「数据与运维」默认首页：底层原始数据资产全景、交互式字段字典（来自 schemas.py）与目录库体量巡检。"""

from __future__ import annotations

import pandas as pd
import streamlit as st

from quant_core.config import Settings
from quant_core.schemas import SCHEMAS
from quant_core.workbench_api import auction_verification_summary, workspace_health_summary
from ui.components import provenance_bar
from ui.report_layout import facts, section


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
    section("底层数据资产全景", "原始行情、开盘竞价、1 分钟线、龙虎榜与 PIT 财务覆盖总览")
    summary = workspace_health_summary(settings)
    registry = summary["registry"]
    audit = registry.get("state_duckdb_audit") or {}
    datasets = registry.get("datasets") or {}
    v10 = summary.get("financial_canonical_v10") or {}
    auction_stat = auction_verification_summary(settings)

    provenance_bar(
        dataset=registry.get("kind", "warehouse_master_registry_v1"),
        as_of=registry.get("generated_at", "")[:19].replace("T", " ") + " UTC",
        mode="实时只读巡检",
    )

    active_dbs = audit.get("active_domains") or {}
    legacy_groups = audit.get("legacy_groups") or {}
    legacy_count = sum(int(g.get("count", 0)) for g in legacy_groups.values())
    auc_totals = auction_stat.get("totals") or {}
    auc_verified = auc_totals.get("verified_traded", 0) + auc_totals.get("verified_no_trade", 0)
    auc_unverified = auc_totals.get("screen_unverified", 0)
    facts(
        [
            ("开盘竞价独立核准", f"{auc_verified:,} 行（待核 {auc_unverified:,}）" if auction_stat.get("available") else "未建库"),
            ("1 分钟行情已发布", f"{(datasets.get('minute_bars') or {}).get('sessions', 0):,} 日"),
            ("龙虎榜已登记", f"{(datasets.get('lhb') or {}).get('sessions', 0):,} 日"),
            ("活跃域库 / 历史封存", f"{len(active_dbs)} 个 / {legacy_count:,} 个"),
            (
                "单层财务库 v10",
                f"已物化 {v10.get('month_count', 0)} 月" if v10.get("materialized") else "未物化（自动走四层链）",
            ),
        ]
    )

    domain_labels = {
        "closing_daily": "盘后收盘日线与估值",
        "opening_auction": "开盘集合竞价（09:25）",
        "minute_bars": "1 分钟行情（普通/后复权）",
        "lhb": "龙虎榜（事件与席位）",
        "financial_pit": "PIT 财务三表与估值特征",
    }
    ds_rows = []
    for name, meta in datasets.items():
        coverage_text = (
            f"{meta.get('first_day')} .. {meta.get('latest_day')}（{meta.get('sessions'):,} 日）"
            if meta.get("sessions")
            else str(meta.get("latest_version") or "—")
        )
        ds_rows.append(
            {
                "数据域": domain_labels.get(name, name),
                "状态": "可用" if meta.get("available") else "未就绪",
                "覆盖范围": coverage_text,
                "唯一推荐读入口": meta.get("reader", "—"),
            }
        )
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
            f"目录库体量与历史封存分布（总计 {audit.get('total_bytes', 0) / (1024**3):.2f} GiB）",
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
