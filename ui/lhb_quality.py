"""已发布龙虎榜的只读工作台。"""

import pandas as pd
import streamlit as st

from quant_core.lhb_catalog import catalog, db_path, query, status
from quant_core.lhb_collect import END, START, plan
from quant_core.lhb_source import DETAIL, LIST
from quant_core.locking import DuckDBIOError

LABEL = {
    "trade_date": "上榜日",
    "stock_code": "股票",
    "type": "榜单类型",
    "reason": "上榜原因",
    "start_date": "异动开始",
    "end_date": "异动结束",
    "amount": "金额（原报）",
    "volume": "数量（原报）",
    "side": "方向",
    "rank": "排名",
    "agency": "营业部",
    "b_value": "买入金额（原报）",
    "s_value": "卖出金额（原报）",
    "event_match": "与榜单对应",
    "quality": "核验状态",
    "state": "回包状态",
    "target_rows": "范围内行数",
    "placeholder_rows": "空席位行",
    "unmatched_rows": "对应不到榜单",
    "ambiguous_rows": "对应待核",
    "raw_receipt_sha256": "原件回执 SHA-256",
    "received_at": "本次实收（UTC）",
}
SIDES = {"buy": "买榜", "sell": "卖榜", "cum": "累计"}
MATCH = {
    "matched": "已对应",
    "ambiguous": "多个候选事件",
    "no_matching_event": "缺对应榜单",
    "unresolved_identity_or_key": "身份或原因待核",
}
STATE = {
    "received": "有记录",
    "empty_unverified": "空回待核",
    "seat_fields_unavailable": "席位字段全空",
    "contains_placeholders": "部分席位字段为空",
    "confirmed_empty": "已证实当日无记录",
}
METHOD = {LIST: "榜单", DETAIL: "席位明细"}


def frame(rows, columns):
    df = pd.DataFrame(rows)
    for key, labels in (("side", SIDES), ("event_match", MATCH), ("state", STATE), ("method", METHOD)):
        if key in df:
            df[key] = df[key].replace(labels)
    return df.reindex(columns=columns).rename(columns=LABEL | {"method": "接口"})


def lhb_quality(settings, *, selected_day=None):
    st.subheader("沪深 A 股龙虎榜")
    if not db_path(settings).is_file():
        st.info("本地还没有已发布的龙虎榜月份。")
        return
    try:
        summary = status(settings)
    except DuckDBIOError:
        st.warning("龙虎榜目录库正在被后台任务写入，请稍后刷新重试。")
        return
    c1, c2, c3 = st.columns(3)
    c1.metric("已发布交易日", f"{summary['sessions']:,}")
    c2.metric("上榜事件记录", f"{summary['events']:,}")
    c3.metric("有席位内容的明细", f"{summary['seats'] - summary.get('placeholders', 0):,}")
    account = summary.get("account", {})
    if account:
        st.caption(
            f"市场交易与资金当日实收 {summary['billing'].get('response_bytes', 0) / 1024**2:,.1f} MiB · "
            f"账号可用 {account['remaining_bytes'] / 1024**3:.2f} / {account['budget_bytes'] / 1024**3:.0f} GiB · "
            f"每分钟上限 {account['requests_per_minute']} 次"
        )
    run = summary.get("run") or {}
    if run.get("phase") == "quota_wait" and run.get("retry_at"):
        resume = pd.Timestamp(run["retry_at"], unit="s", tz="UTC").tz_convert("Asia/Shanghai")
        st.info(f"等待账号额度 · {resume:%Y-%m-%d %H:%M}（北京时间）复查，断点 {run.get('day', '')}。")
    try:
        with catalog(settings) as db:
            days = [
                r[0]
                for r in db.execute(
                    "select distinct trade_date::varchar from lhb_coverage order by 1 desc"
                ).fetchall()
            ]
            issue_rows = (
                db.execute("""select trade_date,method,state,target_rows,unmatched_rows,ambiguous_rows,flagged_rows
                from lhb_coverage where state<>'received' or unmatched_rows+ambiguous_rows+flagged_rows>0
                order by 1 desc,2""")
                .df()
                .to_dict("records")
            )
    except DuckDBIOError:
        st.warning("龙虎榜目录库正在被后台任务写入，请稍后刷新重试。")
        return
    if selected_day is not None and selected_day not in days:
        st.info(f"{selected_day} 尚无已登记的龙虎榜回包。")
        return
    if not days:
        return
    key = f"lhb_mode_{selected_day}" if selected_day is not None else "lhb_mode"
    mode = st.radio("查询方式", ["按交易日", "按股票"], horizontal=True, key=key)
    day = None
    initial = st.query_params.get("lhb_day")
    if mode == "按交易日":
        if selected_day is not None:
            day = selected_day
            st.caption(f"龙虎榜交易日 · {day}")
        else:
            if initial and initial not in days:
                st.info(f"{initial} 尚无已登记的龙虎榜回包。")
                return
            day = st.selectbox(
                "龙虎榜交易日", days, index=days.index(initial) if initial in days else 0, key="lhb_day_select"
            )
    elif selected_day:
        st.caption(f"按股票查看全部已发布日期 · {days[-1]} 至 {days[0]}")
    code = st.text_input(
        "龙虎榜股票代码",
        value=st.query_params.get("lhb_symbol", ""),
        placeholder="如 001314.SZ",
        key="lhb_code_input",
    ).strip()
    if mode == "按股票" and not code:
        st.caption("输入股票代码可查看已发布区间的历次上榜和席位。")
    else:
        try:
            result = query(settings, day=day, symbol=code or None, first=days[-1], last=days[0])
        except ValueError:
            st.info("请输入六位股票代码，也可加 .SH 或 .SZ。")
            return
        if result["events"]:
            st.markdown("**上榜事件**")
            st.dataframe(
                frame(
                    result["events"],
                    [
                        "trade_date",
                        "stock_code",
                        "type",
                        "reason",
                        "start_date",
                        "end_date",
                        "amount",
                        "volume",
                    ],
                ),
                hide_index=True,
            )
        else:
            st.caption("当前查询范围内没有榜单记录。")
        with st.expander("席位明细", expanded=True):
            options = {
                e[
                    "event_id"
                ]: f"{e['trade_date']} · {e['stock_code']} · {e['type']} · {e['reason']}（{e['start_date']} 至 {e['end_date']}）"
                for e in result["events"]
                if e["event_id"]
            }
            selected = st.selectbox(
                "对应上榜事件",
                [None, *options],
                format_func=lambda v: options.get(v, "全部明细"),
                key="lhb_event",
            )
            seats = [s for s in result["seats"] if not selected or s["event_id"] == selected]
            missing = sum(s.get("row_kind") == "source_placeholder" for s in seats)
            if missing:
                st.caption(f"{missing:,} 条原记录只有上榜原因，席位、排名和量额缺失。")
            seats = [s for s in seats if s.get("row_kind") != "source_placeholder"]
            if seats:
                st.dataframe(
                    frame(
                        seats,
                        [
                            "trade_date",
                            "stock_code",
                            "type",
                            "reason",
                            "side",
                            "rank",
                            "agency",
                            "b_value",
                            "s_value",
                            "event_match",
                        ],
                    ),
                    hide_index=True,
                )
            else:
                st.caption("当前查询范围内没有可展示的席位。")
        with st.expander("入库依据"):
            st.caption(
                "榜单与席位按各自回包保存。页面显示的更新时间窗用于安排采集，历史盘中可用时间另行核验。"
            )
            if result["coverage"]:
                st.table(
                    frame(
                        result["coverage"],
                        ["trade_date", "method", "state", "target_rows", "raw_receipt_sha256"],
                    )
                )
            st.dataframe(
                pd.DataFrame(result["versions"]).rename(
                    columns={"month": "月份", "version": "版本", "manifest_sha256": "发布清单 SHA-256"}
                ),
                hide_index=True,
            )
    with st.expander("覆盖与待查日期", on_change="rerun", key="lhb_coverage_open") as overview:
        if not overview.open:
            return
        frozen = plan(settings, START, END)
        pending = sorted(set(frozen["days"]) - set(days), reverse=True)
        st.caption(
            f"初始区间 {len(frozen['days']):,} 个交易日，待发布 {len(pending):,} 天。"
            f"已发布数据中有 {summary.get('placeholders', 0):,} 行席位字段全空。"
        )
        if issue_rows:
            st.dataframe(
                frame(
                    issue_rows,
                    ["trade_date", "method", "state", "target_rows", "unmatched_rows", "ambiguous_rows"],
                ),
                hide_index=True,
            )
        if pending:
            st.dataframe(pd.DataFrame({"待发布交易日": pending}), hide_index=True)
