"""Single-security research with as-observed fields and retrospective evidence."""
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

from ui import backtest as bt
from ui.backtest_page import trade_detail
from ui.components import (PAGES, chart, field, jump, lines, note_target, paged, stock_input, table, summary, detail)
from ui.presentation import HELP, label, money, percent, value_label
from ui.research_views import stock_events


def stock_page(research, start, end):
    st.header(PAGES[4])
    code = stock_input(default="")
    if not code:
        summary("**从一只股票追踪价格、预测、交易和事件。** 输入完整证券代码即可开始，也可以从模型或回测表格选中股票进入。",
                "跨页跳转保留已选版本、策略、相位和日期。历史事件按生效日展示，缺失公告日期保持未知。")
        st.info("输入交易代码，或从预测、回测、质量记录跳转。")
        return
    summary(f"**{code} · 个股研究** 查看普通价格走势、模型排名和实际模拟买卖，核对收益能否兑现。",
            "未来价格收益、账户交易损益与公告证据分别展示。普通价格与后复权价格不可混用。")
    if st.button("记录该股票的研究备注"):
        note_target("stock", code, research)
        jump(PAGES[5])
    section = field("stock_section", st.radio, "诊断内容", "行情与特征",
                    options=["行情与特征", "预测", "模拟交易", "证券事件"], horizontal=True)
    if section == "预测":
        ranks = research.stock_ranks(code, start, end)
        if not ranks.empty:
            last = ranks.iloc[-1]
            a, b, c = st.columns(3)
            a.metric("最近预测排名", f"{last.xgb_rank:,}", help="名次越小，模型分数越高。只在该信号日排名池内比较。")
            b.metric("最近预测价格收益", percent(last.xgb), help=HELP["xgb"])
            c.metric("入选前4名次数", f"{int(ranks.top4.sum()):,}", help="所选日期范围内的入选证券日数，不等于实际买入次数。")
            st.caption(f"最近信号日 {str(last.trade_date)[:10]} · {HELP['label_open_post_20']}")
        a, b = st.columns(2)
        with a:
            lines(research, ranks, "trade_date", "xgb", "stock_score")
        with b:
            if not ranks.empty:
                fig = go.Figure(go.Scatter(x=ranks.trade_date, y=ranks.xgb_rank, name="当日预测排名"))
                fig.update_yaxes(autorange="reversed", title="当日预测排名（1为最高）")
                chart(research, fig, "stock_rank")
        table(research, ranks, "stock_ranks", export=True)
    elif section == "模拟交易":
        show_trades(research, code, start, end)
    elif section == "证券事件":
        show_events(research, code, start, end)
    else:
        show_prices(research, code, start, end)


def show_prices(research, code, start, end):
    data = research.stock_history(code, start, end)
    if data.empty:
        st.info("选定区间没有该交易代码的候选行情。")
        return
    last = data.iloc[-1]
    a, b, c = st.columns(3)
    a.metric("最近普通收盘价", money(last.close))
    b.metric("最近成交额（人民币）", money(last.amount_cny))
    c.metric("20日动量", percent(last.mom_20))
    st.caption(f"所选区间最后候选日 {str(last.trade_date)[:10]}，共 {len(data):,} 条记录。缺失值保留未知。")
    st.caption("K线使用普通未复权价格。动量和可观察收益使用已核验的后复权价格。量额为股与人民币元。")
    overlays = field("momentum", st.multiselect, "叠加动量（独立纵轴）", [],
                     options=["mom_5", "mom_10", "mom_20"], format_func=label)
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[.72, .28],
                        specs=[[{"secondary_y": True}], [{"secondary_y": True}]])
    fig.add_trace(go.Candlestick(x=data.trade_date, open=data.open, high=data.high, low=data.low,
                                 close=data.close, name="普通价格K线",
                                 increasing_line_color="#C46652", decreasing_line_color="#178A83"), row=1, col=1, secondary_y=False)
    fig.add_trace(go.Bar(x=data.trade_date, y=data.volume_shares, name="成交量（股）"),
                  row=2, col=1, secondary_y=False)
    fig.add_trace(go.Scatter(x=data.trade_date, y=data.amount_cny / 1e8, name="成交额（亿元）"),
                  row=2, col=1, secondary_y=True)
    for overlay in overlays:
        fig.add_trace(go.Scatter(x=data.trade_date, y=data[overlay], name=label(overlay)),
                      row=1, col=1, secondary_y=True)
    fig.update_yaxes(title="普通价格（人民币元）", row=1, col=1, secondary_y=False)
    fig.update_yaxes(title="动量", tickformat=".0%", row=1, col=1, secondary_y=True)
    fig.update_yaxes(title="成交量（股）", row=2, col=1, secondary_y=False)
    fig.update_yaxes(title="成交额（亿元）", row=2, col=1, secondary_y=True)
    fig.update_layout(xaxis_rangeslider_visible=False, height=540)
    chart(research, fig, "stock_prices")
    with detail("逐日行情、动量与标签明细"):
        table(research, data, "stock_prices", export=True)


def show_events(research, code, start, end):
    st.caption("公告及审计事件为回溯证据。披露时间缺失时保持未知，历史筛选不会把未来生效事件带回过去。")
    events = stock_events(research, code)
    if not events.empty:
        first, last = start.isoformat(), end.isoformat()
        visible = events[events.date.between(first, last)].copy()
        visible["historical_availability"] = visible.known_at.apply(
            lambda value: "未知" if pd.isna(value) else f"公告标注 {value}")
        if not visible.empty:
            names = visible.event.map(lambda x: value_label("event", x))
            axis_names = names.map(lambda text: text if len(text) <= 16 else text[:16] + "…")
            fig = go.Figure(go.Scatter(x=visible.date, y=axis_names, customdata=names,
                                       mode="markers", marker=dict(size=12, color="#3377BB"),
                                       hovertemplate="%{x|%Y-%m-%d}<br>%{customdata}<extra></extra>"))
            fig.update_layout(height=290, xaxis_title="事件生效日", yaxis_title="")
            days = sorted(visible.date.unique())
            fig.update_xaxes(tickformat="%Y-%m-%d", tickvals=days if len(days) <= 8 else None)
            chart(research, fig, "event_timeline")
        table(research, visible, "stock_events", export=True)
    data = research.stock_history(code, start, end)
    if not data.empty:
        status = data[["trade_date", "is_st", "is_suspended"]].copy()
        comparable = status[["is_st", "is_suspended"]].astype("string").fillna("unknown")
        changed = comparable.ne(comparable.shift()).any(axis=1)
        st.write("候选日 ST／停牌状态变化")
        st.caption("首行是区间起点观测，后续为相邻候选日状态变化。来源为所选版本的逐日状态，缺行不推断复牌。")
        table(research, status[changed], "stock_status", export=True)


def show_trades(research, code, start, end):
    if not research.review:
        st.info("该模型暂无冻结回测。")
        return
    choices = list(research.review["backtest"])
    strategy = field("strategy", st.selectbox, "策略", choices[-1], options=choices, format_func=bt.STRATEGIES.get)
    phase = field("phase", st.selectbox, "调仓相位", 0, options=list(range(21)))
    scenario = field("stock_scenario", st.selectbox, "冻结情景", "base", options=list(research.review["execution"]),
                     format_func=lambda value: value_label("scenario", value))
    if research.attribution and scenario == "base" and strategy in {
            item["strategy"] for item in research.attribution["path_summary"]}:
        rows = paged(lambda page: bt.lots(research, [strategy], phase, start, end, code=code, page=page),
                     "stock_lots")
        if not rows.empty:
            st.write(f"本页 {len(rows)} 笔交易 · 净损益 {money(rows.net_pnl.sum())}（人民币）")
            if rows.sale_date.isna().any():
                st.warning("包含尚未退出的仓位，最终回收价值未知。净损益含冻结账面估值。")
        st.caption("选中交易行可核对买入、计划退出、实际退出与失败卖单。记录按买入日筛选。")
        row = table(research, rows, "stock_lots", select=True, export=True)
        if row is not None:
            trade_detail(research, row, "stock")
            if st.button("记录该交易的研究备注"):
                note_target("trade", f"{row.strategy}/{row.phase}/{row.security_id}/{row.due_date.date()}", research)
                jump(PAGES[5])
    else:
        st.caption("当前策略和情景的逐笔归因暂无发布，以下展示冻结订单。")
    order = paged(lambda page: bt.stock_orders(research, code, strategy, phase, scenario, start, end, page),
                  "stock_orders")
    row = table(research, order, "stock_orders", select=True, export=True)
    if row is not None:
        with detail("订单原始字段", technical=True):
            st.json(row.to_json(date_format="iso"))
