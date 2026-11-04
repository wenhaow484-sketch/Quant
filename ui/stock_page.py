"""Single-security research with as-observed fields and retrospective evidence."""
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

from ui import backtest as bt
from ui.backtest_page import trade_detail
from ui.components import (PAGES, chart, field, jump, lines, note_target, paged, stock_input, table)
from ui.research_views import stock_events


def stock_page(research, start, end):
    st.header(PAGES[4])
    code = stock_input(default="")
    if not code:
        st.info("输入交易代码，或从预测、回测、质量记录跳转。")
        return
    st.subheader(code)
    if st.button("记录该股票的研究备注"):
        note_target("stock", code, research)
        jump(PAGES[5])
    section = field("stock_section", st.radio, "诊断内容", "行情与特征",
                    options=["行情与特征", "预测", "模拟交易", "证券事件"], horizontal=True)
    if section == "预测":
        ranks = research.stock_ranks(code, start, end)
        lines(research, ranks, "trade_date", "xgb", "stock_score")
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
    st.caption("K线使用普通未复权价格。动量和可观察收益使用已核验的后复权价格。量额为股与人民币元。")
    overlays = field("momentum", st.multiselect, "叠加动量（独立纵轴）", [],
                     options=["mom_5", "mom_10", "mom_20"])
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[.72, .28],
                        specs=[[{"secondary_y": True}], [{"secondary_y": True}]])
    fig.add_trace(go.Candlestick(x=data.trade_date, open=data.open, high=data.high, low=data.low,
                                 close=data.close, name="普通 OHLC"), row=1, col=1, secondary_y=False)
    fig.add_trace(go.Bar(x=data.trade_date, y=data.volume_shares, name="成交量（股）"),
                  row=2, col=1, secondary_y=False)
    fig.add_trace(go.Scatter(x=data.trade_date, y=data.amount_cny, name="成交额（元）"),
                  row=2, col=1, secondary_y=True)
    for overlay in overlays:
        fig.add_trace(go.Scatter(x=data.trade_date, y=data[overlay], name=overlay),
                      row=1, col=1, secondary_y=True)
    fig.update_layout(xaxis_rangeslider_visible=False, height=540)
    chart(research, fig, "stock_prices")
    table(research, data, "stock_prices", export=True)


def show_events(research, code, start, end):
    st.caption("公告及审计事件为回溯证据。披露时间缺失时保持未知，历史筛选不会把未来生效事件带回过去。")
    events = stock_events(research, code)
    if not events.empty:
        first, last = start.isoformat(), end.isoformat()
        visible = events[events.date.between(first, last)].copy()
        visible["historical_availability"] = visible.known_at.apply(
            lambda value: "未知" if pd.isna(value) else f"公告标注 {value}")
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
    scenario = field("stock_scenario", st.selectbox, "冻结情景", "base", options=list(research.review["execution"]))
    if research.attribution and scenario == "base" and strategy in {
            item["strategy"] for item in research.attribution["path_summary"]}:
        rows = paged(lambda page: bt.lots(research, [strategy], phase, start, end, code=code, page=page),
                     "stock_lots")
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
        st.json(row.to_json(date_format="iso"))
