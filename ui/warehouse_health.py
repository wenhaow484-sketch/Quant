"""「数据与运维」的总览、指数榜单和专题书签路由。"""

from __future__ import annotations

from typing import Any

import streamlit as st

from quant_core.config import Settings
from quant_core import data_api

DOMAIN_LABELS: dict[str, str] = {
    "historical_daily": "历史日线行情与标签（整月归档）",
    "closing_daily": "盘后日线与估值（当月逐日增量）",
    "closing_monthly": "整月接续（日线、估值和到期收益）",
    "opening_auction": "开盘集合竞价（09:25）",
    "minute_bars": "1 分钟行情（普通/后复权）",
    "lhb": "龙虎榜（事件与席位）",
    "ths_indices": "同花顺指数与板块",
    "financial_pit": "PIT 财务与估值特征（主区）",
    "early_financial": "早期财务三表底稿与市值（历史回补）",
}

LEGACY_DOMAIN_LINKS = {
    "closing": "daily", "auction": "opening_auction", "minute": "minute_bars",
    "lhb": "lhb", "finance": "finance",
}


def dataset_overview_rows(datasets: dict[str, dict[str, Any]]) -> list[dict[str, str]]:
    """将 dataset_inventory() 格式化为清晰无歧义的资产覆盖表行（区分全历史整月归档与当月逐日增量）。"""
    hist_latest = (datasets.get("historical_daily") or {}).get("latest_month")
    rows: list[dict[str, str]] = []
    for name, meta in datasets.items():
        if name == "historical_daily" and meta.get("months"):
            core_m = int(meta.get("core_months") or meta["months"])
            extra = f"，含预热共 {core_m} 月" if core_m > int(meta["months"]) else ""
            coverage_text = f"{meta.get('first_month')} 至 {meta.get('latest_month')}（{int(meta['months']):,} 月{extra}）"
        elif name == "closing_daily" and meta.get("sessions"):
            tail = f"，接续 {hist_latest} 整月归档" if hist_latest else ""
            coverage_text = f"{meta.get('first_day')} 至 {meta.get('latest_day')}（{int(meta['sessions']):,} 日{tail}）"
        elif name == "ths_indices" and meta.get("first_day") and meta.get("latest_day"):
            coverage_text = f"{meta['first_day']} 至 {meta['latest_day']}"
        elif meta.get("sessions"):
            coverage_text = f"{meta.get('first_day')} 至 {meta.get('latest_day')}（{int(meta['sessions']):,} 日）"
        elif meta.get("months"):
            ver = f" · {meta['latest_version']}" if meta.get("latest_version") else ""
            coverage_text = f"{meta.get('first_month')} 至 {meta.get('latest_month')}（{int(meta['months']):,} 月{ver}）"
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


@st.dialog("数据范围", width="large")
def show_inventory(settings: Settings) -> None:
    rows = dataset_overview_rows(data_api.dataset_inventory(settings))
    st.dataframe(rows, width="stretch", hide_index=True)
    st.caption("可用表示有发布记录，逐股缺口请在交易日明细核对。")


def data_assets_overview(settings: Settings) -> None:
    """旧专题书签仍可查看原明细，常规导航统一进入总览。"""
    if st.query_params.get("view") == "ths-indices":
        from ui.ths_index_quality import render_ths_indices

        st.button("← 返回研究数据总览", key="ths_return_home", on_click=_return_home)
        render_ths_indices(settings)
        return
    legacy_domain = LEGACY_DOMAIN_LINKS.get(st.query_params.get("view", ""))
    if legacy_domain:
        from ui.data_domain_details import render_domain_detail

        st.button("← 返回研究数据总览", key="data_ops_return_home", on_click=_return_home)
        render_domain_detail(settings, legacy_domain)
        return

    from ui.research_data_coverage import operations_home, render_research_coverage

    if st.query_params.get("coverage_domain") or st.query_params.get("view") == "calendar":
        render_research_coverage(settings)
    else:
        operations_home(settings)


def _return_home() -> None:
    st.query_params.from_dict({"page": "数据与运维", "view": "overview"})
