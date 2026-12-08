"""Published Tonghuashun index rankings, breadth and dated constituent evidence."""
from datetime import date

import pandas as pd
import streamlit as st

from quant_core.data_api import (
    read_ths_index_members, read_ths_index_ranking, ths_index_continuity,
    ths_index_member_coverage, ths_index_quote_coverage, ths_index_status,
)
from ui.report_layout import section


GROUPS = {"同花顺指数": "combined", "概念指数": "concept", "大盘风向（样本）": "wind"}
FIELDS = {"name": "指数", "index_code": "代码", "pct_change": "涨幅 %", "limit_up_count": "涨停家数",
          "pct_10d": "10 日涨幅 %", "pct_ytd": "年初至今 %", "up_count": "上涨家数",
          "down_count": "下跌家数", "close": "收盘点位"}


@st.cache_data(ttl=45, show_spinner=False)
def _rank(settings, day, group):
    return read_ths_index_ranking(settings, day, group)


@st.cache_data(ttl=45, show_spinner=False)
def _coverage(settings, day):
    return ths_index_member_coverage(settings, day)


@st.cache_data(ttl=60, show_spinner=False)
def _history(settings, start, end, wind):
    return ths_index_quote_coverage(settings, start, end, wind=wind)


@st.cache_data(ttl=60, show_spinner=False)
def _list_history(settings, start, end):
    from quant_core.data_api import ths_index_interval_status

    return ths_index_interval_status(settings, start, end)


def render_ths_indices(settings):
    section("同花顺板块与指数", "按交易日查看指数涨幅、涨跌家数和成分股")
    info = ths_index_status(settings)
    domains = info["domains"]
    last_day = (domains.get("quotes", {}).get("last_date")
                or domains.get("directory", {}).get("last_date"))
    if not last_day:
        st.info("尚无已发布的指数目录或行情。")
        return

    tabs, dates = st.columns([3, 1])
    label = tabs.radio("榜单", list(GROUPS), horizontal=True, label_visibility="collapsed", key="ths_group")
    selected = dates.date_input("交易日", value=date.fromisoformat(last_day), min_value=date(2013, 1, 1),
                                max_value=max(date.today(), date.fromisoformat(last_day)), key="ths_date")
    day = selected.isoformat()
    records = _rank(settings, day, GROUPS[label])
    if label == "同花顺指数":
        st.caption("覆盖 iFinD 概念与二级行业目录。交易软件综合榜仅部分条目有截图核对依据。")
    if not records:
        st.info("在所选日期及之前，还没有可用于这个榜单的目录快照。")
        return
    as_of = records[0]["directory_date"]
    if as_of != day:
        st.caption(f"名单沿用 {as_of} 的目录快照。两次快照之间的进出和更名仍可能有遗漏。")

    qualified = sum(r.get("pct_change") is not None for r in records)
    counted = sum(r.get("status") == "verified" for r in records)
    a, b, c = st.columns(3)
    a.metric("目录内指数", f"{len(records):,}")
    b.metric("当日有涨幅", f"{qualified:,} / {len(records):,}")
    c.metric("涨跌家数已核", f"{counted:,} / {len(records):,}")
    table = pd.DataFrame.from_records(records).reindex(columns=list(FIELDS))
    for col in ("pct_change", "pct_10d", "pct_ytd", "close"):
        table[col] = pd.to_numeric(table[col]).round(2)
    for col in ("up_count", "down_count", "limit_up_count"):
        table[col] = pd.array([r.get(col) if r.get("status") == "verified" else None for r in records], dtype="Int64")
    if label == "同花顺指数":
        table["名单依据"] = ["软件截图核对" if r["group"] == "combined" else "iFinD 概念目录"
                             if r["group"] == "concept" else "iFinD 二级行业目录" for r in records]
    st.dataframe(table.rename(columns=FIELDS), hide_index=True, width="stretch", height=410)
    st.caption("涨跌家数采用 iFinD 指数原口径。空白表示缺少已核数值。")

    by_code = {r["index_code"]: r for r in records}
    code = st.selectbox("查看成分股", list(by_code), format_func=lambda k: f"{by_code[k]['name']} · {k}",
                        key="ths_member_code")
    kind = st.radio("名单来源", ["指数成分", "板块成分"], key="ths_member_source", horizontal=True)
    members = read_ths_index_members(settings, day, code, kind="index" if kind == "指数成分" else "block")
    if members:
        in_project = sum(bool(row["domestic_a"]) for row in members)
        st.caption(f"供方返回 {len(members):,} 只，其中沪深普通 A 股 {in_project:,} 只。"
                   f"取件时间（UTC）{members[0]['observed_at']}。")
        member_fields = {"stock_code": "股票代码", "stock_name": "股票名称", "domestic_a": "沪深普通 A 股",
                         "evidence_kind": "核验方式", "receipt_id": "原始回执"}
        st.dataframe(pd.DataFrame(members)[list(member_fields)].rename(columns=member_fields),
                     hide_index=True, width="stretch", height=240)
    else:
        st.info(f"{day} 暂无此指数已核准的{kind}名单。")
    with st.expander("优先核对的 16 个指数 · 覆盖进度", key="ths_scope", on_change="rerun") as details:
        if details.open:
            coverage = _coverage(settings, day)
            for name, field in (("指数成分", "index_members"), ("板块成分", "block_members"), ("涨跌家数", "breadth")):
                item = coverage[field]
                st.write(f"{name} · 当日 {item['observed']}/{item['expected']}，"
                         f"最近适用名单全部核准日 {item['latest_priority_complete'] or '暂无'}")
            st.caption("早于本次取件日的成分回包属于历史回查。回测时还需要当时可得的证据。")
            parallel = ths_index_continuity(settings)
            st.caption(f"更新来源 iFinD · 备用接口已实测 {parallel['compared_days']} 日，"
                       f"其中 {parallel['matched_days']} 日的样本一致，目标 {parallel['required_days']} 日。")
    with st.expander("历史日行情 · 已归档与缺口", key="ths_quote_history", on_change="rerun") as hist:
        if hist.open:
            start = st.selectbox("覆盖区间", ("2020-01-01", "2013-01-01"), key="ths_hist_start")
            end = last_day if start == "2020-01-01" else min("2019-12-31", last_day)
            report = _history(settings, start, end, GROUPS[label] == "wind")
            totals = report["total"]
            st.write(f"{start} 至 {end} · {report['sessions']:,} 个交易日 · "
                     f"七字段齐 {totals['complete']:,} / 应有 {totals['expected']:,} 个指数日")
            st.caption(f"部分字段 {totals['partial']:,}，缺行情 {totals['missing']:,}。"
                       "分母按已收录目录和官方启用区间计算；早期目录之间可能还有未收录指数。")
            if report["gaps"]:
                st.dataframe(pd.DataFrame(report["gaps"]).rename(columns={"index_code": "指数代码", "expected": "应有",
                             "complete": "七字段齐", "partial": "部分字段", "missing": "缺行情"}),
                             hide_index=True, width="stretch", height=220)
            if GROUPS[label] != "wind" and st.checkbox(
                "查看同期成分与家数覆盖", key="ths_list_history",
                help="按上方所选区间统计。涨跌家数覆盖已收录的主榜指数，成分名单覆盖 16 个重点指数。",
            ):
                history = _list_history(settings, start, end)
                for key, title in (("breadth", "官方涨跌家数"), ("index_members", "16 个重点指数 · 指数成分"),
                                   ("block_members", "16 个重点指数 · 板块成分")):
                    counts = history[key]
                    st.write(f"{title} · 已核 {counts['verified']:,} / 应有 {counts['expected']:,} 个指数日，"
                             f"供方缺值 {counts['known_gaps']:,}，尚未取数 {counts['unrequested']:,}。")
