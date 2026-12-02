"""「数据与运维 → 开盘集合竞价」独立一级数据视图（只读、零 duckdb 直连）。"""

from __future__ import annotations

import pandas as pd
import streamlit as st

from quant_core.config import Settings
from quant_core.data_api import read_auction
from quant_core.opening_auction import releases as auction_releases
from quant_core.workbench_api import auction_verification_summary
from ui.components import provenance_bar, stock_code
from ui.report_layout import facts, section


def auction_quality_view(settings: Settings) -> None:
    """展示 2020–2026 开盘集合竞价核准覆盖全貌，并支持按日期/证券代码明细核查。"""
    section("开盘集合竞价（独立数据域）", "09:25 集合竞价价、股数与成交额 · 默认仅采信独立核准记录")
    summary = auction_verification_summary(settings)
    if not summary.get("available"):
        st.info("本地尚未建立开盘集合竞价目录库（stock_opening_auction_v1.duckdb）。")
        return

    totals = summary["totals"]
    rows = summary["rows"]
    first_day = min((r["first_day"] for r in rows), default="—")
    last_day = max((r["last_day"] for r in rows), default="—")
    verified_total = totals["verified_traded"] + totals["verified_no_trade"]
    provenance_bar(
        dataset="opening_auction_daily",
        as_of=f"{first_day} .. {last_day}",
        mode="只读核准视图",
    )
    facts(
        [
            ("覆盖交易日", f"{totals['days']:,} 天"),
            ("独立核准总股日", f"{verified_total:,} 行"),
            ("核准有成交 / 零成交", f"{totals['verified_traded']:,} / {totals['verified_no_trade']:,}"),
            ("待核暂采（screen_unverified）", f"{totals['screen_unverified']:,} 行"),
            ("停牌/不可得", f"{totals['unavailable']:,} 行"),
        ]
    )

    if rows:
        status_df = pd.DataFrame(
            [
                {
                    "核准状态": r["verification_status"],
                    "细类状态": r["status"],
                    "证券日数": r["count"],
                    "起始日": r["first_day"],
                    "截止日": r["last_day"],
                }
                for r in rows
            ]
        )
        with st.expander("按核准状态与细类汇总", expanded=False):
            st.dataframe(status_df, hide_index=True, width="stretch")

    rel_map = auction_releases(settings)
    days = sorted(rel_map, reverse=True)
    if not days:
        return

    section("按日 / 按股查询开盘竞价明细", "默认返回前 200 条预览；填写证券代码可精确查看单股")
    c1, c2, c3 = st.columns([1.1, 1.4, 1.0], vertical_alignment="bottom")
    day = c1.selectbox("交易日", days, key="auction_domain_day")
    raw_code = c2.text_input("证券代码（可选）", placeholder="例如 600519.SH", key="auction_domain_code").strip()
    verified_only = c3.checkbox("仅看独立核准行", value=True, key="auction_domain_verified_only")

    normalized_code: str | None = None
    if raw_code:
        try:
            normalized_code = stock_code(raw_code)
        except ValueError as exc:
            st.info(str(exc))
            return

    frame = read_auction(
        settings,
        day_from=day,
        day_to=day,
        stock_code=normalized_code,
        verified_only=verified_only,
        limit=200,
    )
    if frame.empty:
        st.info("该筛选条件下没有开盘集合竞价记录。")
        return

    total_rows = int(frame.attrs.get("total_rows", len(frame)))
    st.caption(f"{day} 共匹配 {total_rows:,} 条记录，当前预览前 {len(frame):,} 条。")
    show_cols = [
        c
        for c in (
            "trade_date",
            "stock_code",
            "auction_price",
            "auction_volume_shares",
            "auction_amount_cny",
            "verification_status",
            "status",
            "source",
            "amount_basis",
        )
        if c in frame.columns
    ]
    rename_map = {
        "trade_date": "交易日",
        "stock_code": "证券代码",
        "auction_price": "竞价价(元)",
        "auction_volume_shares": "竞价股数",
        "auction_amount_cny": "竞价金额(元)",
        "verification_status": "核准级别",
        "status": "状态",
        "source": "来源",
        "amount_basis": "金额口径",
    }
    st.dataframe(frame[show_cols].rename(columns=rename_map), hide_index=True, width="stretch")
