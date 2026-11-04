"""Interactive exploration of already simulated portfolio paths."""
from datetime import date

import pandas as pd
import plotly.express as px
import streamlit as st

from ui import backtest as bt
from ui.components import (PAGES, chart, context, field, iso_day, jump, note_target, open_stock, paged,
                           stock_input, table, summary, detail, professional)
from ui.presentation import HELP, LABELS, money, percent, value_label
from ui.workspace import validate_draft


OUTCOMES = {
    "": "全部", "on_time_sale": "按期退出", "delayed_sale": "延迟退出",
    "delisted_recovery_unknown": "摘牌锁仓 · 回收未知", "open_unresolved": "仍未退出",
}
METRICS = {
    "nav": "组合净值（相对初始资金）", "cumulative_return": "累计收益", "drawdown": "回撤",
    "cumulative_cost": "累计费用（人民币元）", "positions": "持仓数", "locked_value": "锁仓账面价值（人民币元）",
}


def lab(research, start, end):
    st.header(PAGES[3])
    if research.review is None:
        st.info("所选模型暂无已保存回测结果。")
        return
    headline = st.container()
    review = research.review
    choices = list(review["backtest"])
    left, right, phase_box = st.columns([1.2, 1.8, 1])
    strategy = field("strategy", left.selectbox, "主策略", choices[-1], options=choices, format_func=bt.STRATEGIES.get)
    compare = field("compare", right.multiselect, "叠加对比策略", [],
                    options=choices, format_func=bt.STRATEGIES.get)
    strategies = list(dict.fromkeys([strategy, *compare]))
    phase = field("phase", phase_box.selectbox, "调仓相位", 0, options=[*range(21), "all"],
                  format_func=lambda value: "全部21个相位" if value == "all" else str(value), help=HELP["phase"])
    parameters = detail("研究参数与成交假设")
    with parameters:
        st.caption("参数精确匹配已保存实验才显示结果。未运行的组合可登记为草稿，不会自动回测。")
        c1, c2 = st.columns(2)
        top_n = field("top_n", c1.number_input, "TopN", 4, min_value=1, max_value=1000, step=1, help=HELP["top_n"])
        hold = field("hold", c2.number_input, "持仓市场日", int(review["hold_market_days"]),
                     min_value=1, max_value=252, step=1)
        cost = field("cost", st.selectbox, "成本情景", tuple(review["execution"]["base"][k] for k in bt.COST_FIELDS),
                     options=bt.scenario_options(review, bt.COST_FIELDS),
                     format_func=lambda row: f"佣金 {row[0]:.2%} / 最低 {row[1]} 元 / 印花 {row[2]:.2%} / 滑点 {row[3]:.2%}")
        fill = field("fill", st.selectbox, "成交约束", tuple(review["execution"]["base"][k] for k in bt.FILL_FIELDS),
                     options=bt.scenario_options(review, bt.FILL_FIELDS),
                     format_func=lambda row: f"量额比例上限 {row[0]:.2%} / 涨跌停缓冲 {row[1]:.2%}")
    draft = dict(versions=research.provenance, strategy=strategy, top_n=int(top_n),
                 hold_days=int(hold), phase=int(phase) if phase != "all" else 0,
                 start=start.isoformat(), end=end.isoformat(), hypothesis="",
                 **dict(zip(bt.COST_FIELDS + bt.FILL_FIELDS, cost + fill)))
    with parameters:
        if phase == "all":
            st.caption("选择单一相位后可将参数带入实验草稿。")
        elif st.button("将参数带入实验草稿"):
            validate_draft(draft, research)
            jump(PAGES[5], pending_draft=draft, record_kind="draft")
    scenario = bt.frozen_scenario(review, draft)
    if scenario is None:
        with headline:
            summary("**当前研究参数尚未运行。** 可保存为实验草稿，等待后续受控计算。", "页面不会复用其他参数的净值或收益。")
        st.warning("该参数组合暂无已保存回测结果。")
        return
    context()["stock_scenario"] = scenario
    bounds = bt.nav_bounds(research, strategies, scenario)
    if pd.isna(bounds["first"]):
        st.warning("该参数组合暂无已保存回测结果。")
        return
    st.caption(f"{value_label('scenario', scenario)} · 调仓周期 {review['cycle_market_days']} 市场日 · "
               f"净值账本 {iso_day(bounds['first'])} 至 {iso_day(bounds['last'])}。日期筛选裁剪展示区间。")

    stats = bt.phase_stats(research, strategies, scenario)
    main_stats = stats[stats.strategy.eq(strategy)]
    with headline:
        if phase == "all":
            summary(f"**比较 {bt.STRATEGIES[strategy]} 的 {len(main_stats)} 个调仓起点。** "
                    "结果分散程度反映策略对入场时点的敏感性。", "指标为完整冻结区间各相位的中位数，不自动选择历史最优相位。")
            numbers = main_stats[["total_return", "max_drawdown", "costs", "last_locked_value"]].median()
        else:
            numbers = main_stats[main_stats.phase.eq(phase)].iloc[0]
            summary(f"**{bt.STRATEGIES[strategy]} · 相位 {phase} · {value_label('scenario', scenario)}** "
                    f"完整冻结区间账户收益为 {percent(numbers.total_return)}。继续检查回撤与亏损集中在哪些交易。",
                    f"摘要使用 {iso_day(bounds['first'])} 至 {iso_day(bounds['last'])} 的完整模拟结果。下方日期筛选只裁剪曲线和明细，不重置账户。")
        a, b, c, d = st.columns(4)
        a.metric("模拟账户总收益" + ("中位数" if phase == "all" else ""), percent(numbers.total_return))
        b.metric("最大回撤" + ("中位数" if phase == "all" else ""), percent(numbers.max_drawdown), help=HELP["drawdown"])
        c.metric("交易费用（人民币）", money(numbers.costs))
        d.metric("期末锁仓估值（人民币）", money(numbers.last_locked_value), help="冻结期末账面估值，不代表可卖出金额；最终回收可能未知。")
        if main_stats.last_locked_value.gt(0).any() if phase == "all" else numbers.last_locked_value > 0:
            st.warning("存在期末锁仓估值。卖出受阻或摘牌仓位仍保留在账户中，最终可回收金额未知。")
    if phase != "all":
        inspect_nav(research, start, end, strategy, strategies, phase, scenario)
    with st.expander("相位汇总 · 原冻结完整区间", expanded=phase == "all"):
        if not stats.empty:
            plotted = stats.assign(strategy=stats.strategy.map(bt.STRATEGIES))
            chart(research, px.box(plotted, x="strategy", y="total_return", points="all",
                                   hover_data=["phase", "max_drawdown", "costs"]), "phase_spread")
            numeric = ["total_return", "max_drawdown", "costs", "last_locked_value",
                       "worst_five_share_of_losses"]
            distribution = stats.groupby("strategy")[numeric].agg(["min", "median", "max"])
            distribution.columns = ["_".join(column) for column in distribution.columns]
            table(research, distribution.reset_index(), "phase_distribution", export=True)
            table(research, stats, "phase_results", export=True)
    if scenario == "base" and research.attribution:
        attribution_panel(research, start, end, strategies, None if phase == "all" else phase)
    else:
        st.info("当前情景暂无逐笔生命周期归因。固定相位的日净值仍可钻取原订单和持仓。")


def inspect_nav(research, start, end, strategy, strategies, phase, scenario):
    data = bt.nav(research, strategies, scenario, phase, start, end)
    if data.empty:
        st.info("该日期范围没有冻结净值。")
        return
    st.subheader("账户路径与当日交易")
    st.caption("点击曲线中的日期，下方会显示该策略当天的现金、持仓、订单和损益贡献。可缩放或叠加策略比较。")
    metric = field("nav_metric", st.selectbox, "曲线指标", "nav", options=list(METRICS), format_func=METRICS.get)
    fig = px.line(data, x="date", y=metric, color="strategy", markers=True,
                  custom_data=["strategy", "date"], labels=LABELS | {metric: METRICS[metric]},
                  hover_data={"cash": ":,.2f", "equity": ":,.2f", "positions": True, "locked_value": ":,.2f"})
    fig.update_yaxes(tickformat=".1%" if metric in ("drawdown", "cumulative_return") else ",.2f")
    points = chart(research, fig, "nav", select=True)
    if points:
        series, picked = points[-1]["customdata"][:2]
        point = (series, str(picked))
        if context().get("last_nav_point") != point:
            context().update(inspect_strategy=series, inspect_day=iso_day(picked), last_nav_point=point)
    else:
        context().pop("last_nav_point", None)
    name = field("inspect_strategy", st.selectbox, "日账本策略", strategy, options=strategies,
                 format_func=bt.STRATEGIES.get)
    path = data[data.strategy == name]
    days = [iso_day(day) for day in path.date]
    if not days:
        st.info("对比策略在本区间没有净值。")
        return
    day = field("inspect_day", st.selectbox, "日账本日期", days[0], options=days)
    row = path[path.date.dt.date.eq(day)].iloc[0]
    order = bt.day_records(research, "orders", name, scenario, phase, [day])
    marks = bt.day_records(research, "holdings", name, scenario, phase,
                           [day] if pd.isna(row.previous_date) else [day, iso_day(row.previous_date)])
    holdings = marks[marks.date.dt.date.eq(day)]
    st.write(f"日终净值 ¥{row.equity:,.2f} · 现金 ¥{row.cash:,.2f} · "
             f"持仓估值 ¥{holdings.value.sum():,.2f} · 失败订单 {int(order.status.ne('simulated').sum())}")
    st.caption("当日损益贡献按冻结的日终估值差及成交现金流拆分。")
    with st.expander("当日持仓、订单与损益贡献", expanded=bool(points) or professional()):
        st.write("**当日损益贡献**")
        table(research, bt.day_contributions(marks, order, day), "day_contributions", export=True)
        st.write("**当日持仓 · 选中一行进入个股诊断**")
        selected = table(research, holdings, "day_holdings", select=True, export=True)
        open_stock(selected, "holding_stock")
        st.write("**模拟订单与失败原因**")
        selected = table(research, order, "day_orders", select=True, export=True)
        open_stock(selected, "order_stock")
    with detail("原净值路径"):
        table(research, data, "nav_rows", export=True)


def attribution_panel(research, start, end, strategies, phase):
    covered = [name for name in strategies if any(
        path["strategy"] == name for path in research.attribution["path_summary"])]
    st.subheader("逐笔冻结归因")
    if not covered:
        st.info("所选策略暂无已发布的逐笔归因。")
        return
    st.caption("归因只覆盖基础情景的 XGBoost 与反向动量。持仓天数按日历日，未退出仓位计至冻结期末。")
    a, b, c = st.columns(3)
    with a:
        code = stock_input("trade_code")
    outcome = field("outcome", b.selectbox, "退出结果", "", options=list(OUTCOMES), format_func=OUTCOMES.get)
    sort = field("lot_sort", c.selectbox, "损益排序", "loss", options=["loss", "gain"],
                 format_func={"loss": "亏损优先", "gain": "盈利优先"}.get)
    if st.button("查看 2025-03-11 调仓", disabled=not start <= date(2025, 3, 11) <= end):
        context().update(cycle=date(2025, 3, 11), page_lots=0)
    cycle = field("cycle", st.date_input, "入场日／调仓周期（可留空）", None)
    rows = paged(lambda page: bt.lots(research, covered, phase, start, end,
                                     code=code, outcome=outcome, cycle=cycle, order=sort, page=page), "lots")
    if cycle and not rows.empty:
        st.write(f"本页 {len(rows)} 笔 · 净损益 ¥{rows.net_pnl.sum():,.2f}（含费用及未退出账面估值）")
        if len(covered) == 1 and phase is not None and not code and not outcome and len(rows) < 100 and not context().get("page_lots", 0):
            path = next(x for x in research.attribution["path_summary"]
                        if x["strategy"] == covered[0] and x["phase"] == phase)
            if path["net_pnl"]:
                st.write(f"该周期净损益占完整冻结路径净损益 {rows.net_pnl.sum()/path['net_pnl']:.1%}。")
        fig = px.bar(rows, x="stock_code", y="net_pnl", labels=LABELS,
                     color="outcome", color_discrete_sequence=["#C46652", "#3377BB", "#178A83"])
        for trace in fig.data:
            trace.name = value_label("outcome", trace.name)
        chart(research, fig, "cycle_losses")
    st.caption("按买入日筛选。点击表格行可查看费用、实际持有时间与失败卖单，再进入个股诊断。")
    row = table(research, rows, "lots", select=True, export=True)
    if row is not None:
        trade_detail(research, row, "lab")
        open_stock(row, "lot_stock")
        if st.button("记录该交易的研究备注"):
            note_target("trade", f"{row.strategy}/{row.phase}/{row.security_id}/{row.due_date.date()}", research)
            jump(PAGES[5])


def trade_detail(research, row, key):
    if pd.isna(row.sale_date):
        st.warning("该仓位未模拟退出。最终回收价值未知，冻结账面净损益包含最后可信估值。")
    elif row.outcome == "delayed_sale":
        st.info("模拟退出晚于计划日。")
    orders = bt.trade_orders(research, row)
    filled_buy = orders[orders.side.eq("buy") & orders.status.eq("simulated")]
    if not filled_buy.empty:
        st.write(f"{row.stock_code} · 普通买入价 ¥{filled_buy.iloc[0].ordinary_open:.2f} · "
                 f"{int(row.units):,} 股 · 账面净损益 ¥{row.net_pnl:,.2f}")
    table(research, pd.DataFrame([row]), f"lot_detail_{key}", export=True)
    table(research, orders, f"lot_orders_{key}", export=True)
