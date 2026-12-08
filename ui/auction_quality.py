"""开盘集合竞价的按日明细与发布验收记录。"""

from __future__ import annotations

import pandas as pd
import streamlit as st

from quant_core.config import Settings
from quant_core.data_api import read_auction
from quant_core.workbench_api import (
    auction_monthly_series,
    auction_partition_summary,
    auction_release_days,
    auction_verification_summary,
)
from ui.components import provenance_bar, stock_code
from ui.data_ops_charts import CHART_CONFIG, build_auction_monthly_figure
from ui.report_layout import facts, section


def _release_overview(settings):
    part_summary = auction_partition_summary(settings)
    if not part_summary.get("available"):
        st.info("本地尚未建立开盘集合竞价目录库（stock_opening_auction_v1.duckdb）。")
        return

    totals = part_summary["totals"]
    first_day = str(totals.get("first_day", "—"))
    last_day = str(totals.get("last_day", "—"))
    verified_traded = int(totals.get("verified_traded", 0))
    verified_no_trade = int(totals.get("verified_no_trade", 0))
    verified_total = verified_traded + verified_no_trade
    flagged_total = int(totals.get("flagged", 0))
    provenance_bar(
        dataset="opening_auction_daily",
        as_of=f"{first_day} .. {last_day}",
        mode="只读核准视图",
    )
    facts(
        [
            ("覆盖交易日", f"{int(totals.get('days', 0)):,} 天"),
            ("独立核准总股日", f"{verified_total:,} 行"),
            ("核准有成交 / 零成交", f"{verified_traded:,} / {verified_no_trade:,}"),
            ("标缺 / 停牌不可得", f"{flagged_total:,} 行"),
            ("总记录数", f"{int(totals.get('total_rows', 0)):,} 行"),
        ]
    )

    monthly_fig = build_auction_monthly_figure(auction_monthly_series(settings))
    if monthly_fig is not None:
        st.plotly_chart(monthly_fig, width="stretch", config=CHART_CONFIG)

    with st.expander(
        "按核准状态与细类全表核查（展开时按需扫描全库并缓存）",
        expanded=False,
        on_change="rerun",
        key="auction_full_breakdown_open",
    ) as breakdown_box:
        if breakdown_box.open:
            detail = auction_verification_summary(settings)
            detail_totals = detail.get("totals") or {}
            st.caption(
                f"全表核查结果：待核暂采（screen_unverified）{int(detail_totals.get('screen_unverified', 0)):,} 行 · "
                f"停牌/不可得 {int(detail_totals.get('unavailable', 0)):,} 行"
            )
            rows = detail.get("rows") or []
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
                st.dataframe(status_df, hide_index=True, width="stretch")


def auction_quality_view(settings: Settings, *, selected_day=None) -> None:
    section("开盘集合竞价", "09:25 集合竞价价格、股数与成交额")
    if selected_day is None:
        _release_overview(settings)
    else:
        with st.expander("全期竞价覆盖与验收", on_change="rerun", key="auction_release_overview") as history:
            if history.open:
                _release_overview(settings)
    days = auction_release_days(settings)
    if selected_day is not None and selected_day not in days:
        st.info(f"{selected_day} 尚无已发布的开盘竞价分区。")
        return
    if not days:
        return

    section("按日 / 按股查询开盘竞价明细", "默认返回前 200 条预览；填写证券代码可精确查看单股")
    c1, c2, c3 = st.columns([1.1, 1.4, 1.0], vertical_alignment="bottom")
    day = selected_day
    if day is None:
        day = c1.selectbox("交易日", days, key="auction_domain_day")
    else:
        c1.caption("所选交易日")
        c1.write(day)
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
