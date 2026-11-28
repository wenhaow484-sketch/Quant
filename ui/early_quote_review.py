"""Read a dated quotation review only for the selected monthly publication."""

import json

import pandas as pd
import streamlit as st
from ui.stock_notes import stock_text

from quant_core.config import PROJECT_ROOT


def selected_review(reader, pin, history_id, monthly):
    month = monthly.get(pin["period"])
    if month is None:
        return None
    review = reader.json(pin["review"])
    if review["history_plan"] != history_id or review["period"] != pin["period"]:
        raise ValueError("报价冲突复核的历史计划或月份不符")
    if month["price_plan"] != review["price_plan"]:
        return None
    quality = reader.json(month["base_core"]["quality"])
    if quality.get("lifecycle_addendum") != pin["addendum"]:
        return None
    if reader.json(pin["addendum"])["conflict_review"] != pin["review"]:
        raise ValueError("月度生命周期补充证据与逐条复核版本不符")
    for source in (review["exchange_notice"]["archived"], review["raw_price"], review["raw_suspension"]):
        reader.file(source)
    return review


def show_review(reader, history_id, months, visible_months):
    pin = json.loads((PROJECT_ROOT / "config/early_201907_review_v1.json").read_bytes())
    if pin["period"] not in visible_months:
        return
    review = selected_review(reader, pin, history_id, months)
    if review is None:
        return
    with st.expander(f"{pin['period']} 报价与停牌冲突复核"):
        notice = review["exchange_notice"]
        st.write(
            f"退市整理期最后交易日为 {notice['last_trading_day']}，摘牌日为 {notice['delisting_date']}。"
        )
        records = []
        for row in review["rows"]:
            if row["decision"] != "quarantine_post_delisting_placeholder":
                raise ValueError("当前页面无法解释已发布的报价冲突处置")
            records.append(
                {
                    "证券": stock_text(row["stock_code"]),
                    "行情日期": row["trade_date"],
                    "行情状态原值": row["trade_status"],
                    "停牌矩阵": row["is_suspended"],
                    "当日可入池": row["in_frozen_pool"],
                    "成交量": row["volume"],
                    "成交额": row["amount"],
                    "处置": "隔离摘牌后占位报价",
                }
            )
        st.table(pd.DataFrame(records).set_index("行情日期"))
        st.caption(
            f"原始报价已留存，该证券摘牌前的 {len(review['retained_pool_dates'])} 个池内证券日继续保留。"
        )
        st.link_button(notice["title"], notice["url"])
        st.caption("报价冲突复核 SHA-256 · " + pin["review"]["sha256"])
