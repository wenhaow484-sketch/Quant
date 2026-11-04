"""Model diagnostics and linked equity inspection."""
from datetime import date
from calendar import monthrange
import pandas as pd
import plotly.express as px
import streamlit as st

from ui.components import (PAGES, chart, detail, summary, jump, field, lines, note_target,
                           open_stock, paged, stock_input, table)
from ui.presentation import HELP, LABELS, label, percent, value_label
from ui.backtest import STRATEGIES
from ui.data import PAGE_SIZE
from ui.research_views import (prediction_days, sample_volatility, test_rank_start,
                               topn_population, topn_repeats, topn_sample)


def model_page(research, start, end):
    st.header(PAGES[2])
    model_ref = research.model_file("model.ubj", "model_sha256")
    spec = research.model["spec"]
    stage = field("model_stage", st.selectbox, "数据段", "test", options=["validation", "test"],
                  format_func=lambda item: value_label("stage", item))
    daily = prediction_days(research, stage, start, end)
    valid = daily.xgb_rank_ic.dropna() if "xgb_rank_ic" in daily else pd.Series(dtype=float)
    mean = valid.mean()
    summary(f"**{value_label('stage', stage)}日均 RankIC 为 {mean:.3f}，来自 {len(valid):,} 个有效日。** "
            "先看排序是否稳定，再比较高分股票的未来价格收益和尾部损失。" if len(valid) else
            "**当前展示区间没有可用的预测评价。** 可调整日期或切换数据段。",
            "IC 和 RankIC 衡量预测关系，不能替代扣除费用后的模拟账户收益。下面的 TopN 诊断固定使用样本外测试记录。")
    a, b, c = st.columns(3)
    a.metric("日均 RankIC", f"{mean:.3f}" if len(valid) else "未知", help=HELP["rank_ic"])
    ic = daily.xgb_ic.mean() if "xgb_ic" in daily else float("nan")
    b.metric("日均 IC", f"{ic:.3f}" if pd.notna(ic) else "未知", help=HELP["ic"])
    c.metric("有效评价日", f"{len(valid):,}")
    st.caption("RankIC 比较预测与未来收益的排名，范围−1至1，正值表示排序同向。这里只按有效日等权平均，缺失日不按零计。")
    a, b = st.columns(2)
    if a.button("记录模型备注"):
        note_target("model", research.model_ref.sha256, research)
        jump(PAGES[5])
    if research.review and b.button("打开该模型的冻结回测"):
        jump(PAGES[3], strategy="xgb")

    st.subheader("预测表现与基准比较")
    a, b = st.columns(2)
    metric = field("model_metric", a.selectbox, "指标", "rank_ic",
                   options=["ic", "rank_ic", "q1_return", "q2_return", "q3_return", "q4_return", "q5_return"],
                   format_func=label, help="IC 与 RankIC 是相关系数；各组收益是可观察价格收益，均不是账户净值。")
    available = list(STRATEGIES) if research.review else ["xgb", "momentum"]
    compare = field("model_compare", b.multiselect, "预测比较", ["xgb", "momentum"],
                    options=available, format_func=STRATEGIES.get)
    if not daily.empty and compare:
        selected = {f"{name}_{metric}": STRATEGIES[name] for name in compare}
        data = daily[["trade_date", "decision_year", *selected]].rename(columns=selected)
        fig = px.line(data, x="trade_date", y=list(selected.values()),
                      labels={"value": label(metric), "trade_date": "信号日期"})
        fig.update_yaxes(tickformat=".0%" if metric.endswith("return") else ".2f")
        fig.update_traces(hovertemplate="%{x|%Y-%m-%d}<br>%{y:" +
                          (".2%" if metric.endswith("return") else ".3f") + "}<extra>%{fullData.name}</extra>")
        chart(research, fig, "prediction")
        with detail("年度与逐日预测统计"):
            yearly = data.groupby("decision_year", as_index=False)[list(selected.values())].mean()
            formats = {name: "percent" if metric.endswith("return") else "%.3f" for name in selected.values()}
            st.caption("年度数值为当前日期范围内逐日指标的等权均值；不把每日收益累乘为账户收益。")
            table(research, yearly, "prediction_year", export=True, formats=formats)
            table(research, data, "prediction_days", export=True, formats=formats)
    if research.review:
        topn_panel(research, start, end)
    else:
        st.info("所选模型暂无兼容的排名重放清单。")
    with detail("模型训练口径与来源", technical=True):
        st.write("预测目标 · " + label(spec["target"]))
        st.write("特征 · " + "、".join(label(item) for item in spec["feature_columns"]))
        st.caption(f"训练 {spec['train_start'][:10]} 至 {spec['validation_start'][:10]} · "
                   f"验证至 {spec['test_start'][:10]} · 测试至 {spec['test_end'][:10]}（右端不含，按计划入场日）")
        st.code(f"模型 SHA-256 {model_ref.sha256}", language=None)
        st.json(research.model, expanded=False)


def topn_panel(research, start, end):
    st.subheader("TopN 价格收益与风险")
    st.caption(HELP["top_n"])
    tier = field("tier", st.selectbox, "排名组", "Top4", options=["Top4", "Top10", "Top20", "Top50", "Q1"],
                 format_func=lambda value: "Q1 · 最高分约20%" if value == "Q1" else value)
    if research.attribution:
        st.caption("以下组间比较使用完整冻结测试期，不随顶部日期筛选变化。收益为未来20日可观察价格收益，不是模拟账户收益。")
        tiers = research.query("tiers", "SELECT * FROM read_parquet(?)", [research.output("attribution", "tiers")])
        order = {name: i for i, name in enumerate(["Top4", "Top10", "Top20", "Top50", "Q1"])}
        tiers = tiers.sort_values("tier", key=lambda column: column.map(order)).reset_index(drop=True)
        selected = tiers[tiers.tier.eq(tier)]
        if not selected.empty:
            row = selected.iloc[0]
            a, b, c = st.columns(3)
            a.metric("逐日平均价格收益", percent(row.daily_mean_quote), help=HELP["daily_mean_quote"])
            b.metric("最差5%平均价格收益", percent(row.mean_below_q05), help=HELP["mean_below_q05"])
            c.metric("历史年化波动率中位数", percent(row.median_vol), help=HELP["realized_vol"])
            st.caption(f"{tier} 完整测试期 · 入选证券日 {int(row.selected):,} · 可观察收益 {int(row.observed):,} · "
                       f"收益缺失 {int(row.selected-row.observed):,}。分母为该排名组入选记录，同一证券可重复入选。")
        a, b = st.columns(2)
        with a:
            returns = tiers.melt(id_vars="tier", value_vars=["daily_mean_quote", "mean_below_q05"],
                                  var_name="收益类型", value_name="价格收益")
            returns["收益类型"] = returns["收益类型"].map(label)
            fig = px.bar(returns, x="tier", y="价格收益", color="收益类型", barmode="group",
                         labels={"tier": "排名组"}, color_discrete_sequence=["#3377BB", "#C46652"])
            fig.update_yaxes(tickformat=".0%")
            fig.update_traces(hovertemplate="%{x}<br>%{y:.2%}<extra>%{fullData.name}</extra>")
            chart(research, fig, "topn_return_comparison")
        with b:
            fig = px.bar(tiers, x="tier", y="median_vol", labels=LABELS, color_discrete_sequence=["#178A83"])
            fig.update_yaxes(tickformat=".0%")
            fig.update_traces(hovertemplate="%{x}<br>年化波动率中位数 %{y:.2%}<extra></extra>")
            chart(research, fig, "topn_risk_comparison")
        with detail("各排名组统计与分位数"):
            table(research, tiers, "topn_comparison", export=True)
            table(research, selected, "topn_tiers", export=True)
        for part, title in (("boards", "板块分布"), ("missing", "缺失标签原因"), ("concentration", "重复入选集中度")):
            with detail(title):
                data = research.query(part, "SELECT * FROM read_parquet(?) WHERE tier=?",
                                      [research.output("attribution", part)], parameters=(tier,))
                if part == "missing":
                    st.caption(HELP["label"])
                table(research, data, f"topn_{part}", export=True)
        data = research.query("tier_days", """SELECT * FROM read_parquet(?) WHERE tier=?
            AND trade_date BETWEEN ? AND ? ORDER BY trade_date""",
            [research.output("attribution", "tier_days")], parameters=(tier, start, end))
        with detail("所选日期内的逐日入选收益"):
            lines(research, data, "trade_date", "quote", "topn_days")
            table(research, data, "topn_days", export=True)
        with detail("候选因子诊断 · 完整测试期"):
            st.caption(HELP["realized_vol"] + " " + HELP["amount_ratio"])
            for part in ("factors", "factor_months", "factor_correlations", "factor_extremes"):
                data = research.query(part, "SELECT * FROM read_parquet(?)", [research.output("attribution", part)])
                if part == "factor_correlations":
                    lines(research, data, "trade_date", list(data.columns[1:]), part)
                table(research, data, part, export=True)
    scatter_panel(research, tier, start, end)
    with detail("个股重复入选查询"):
        if field("show_repeats", st.checkbox, "查询逐股入选次数", False):
            code = stock_input("repeat_stock", "重复入选证券代码")
            repeats = paged(lambda page: topn_repeats(research, tier, start, end, code, page, PAGE_SIZE), "topn_repeats")
            row = table(research, repeats, "topn_repeats", select=True, export=True)
            open_stock(row, "repeated_stock")


def scatter_panel(research, tier, start, end):
    st.subheader("探索预测分数与未来收益")
    x = field("scatter_x", st.selectbox, "散点横轴", "xgb", options=["xgb", "amount_cny", "realized_vol"], format_func=label)
    if x == "realized_vol":
        periods = [period for period in research.periods(max(start, test_rank_start(research)), end)
                   if research.ranks(date.fromisoformat(f"{period}-01"), date.fromisoformat(f"{period}-01"))]
        if not periods:
            st.info("该范围暂无排名分区。")
            return
        period = field("scatter_month", st.selectbox, "波动率散点月份", periods[-1], options=periods)
        first = date.fromisoformat(f"{period}-01")
        start, end = max(start, first), min(end, first.replace(day=monthrange(first.year, first.month)[1]))
    sample = topn_sample(research, tier, start, end)
    if sample.empty:
        st.info("该范围没有已保存的测试期排名。")
        return
    if x == "realized_vol":
        sample = sample_volatility(research, sample, period)
    population = topn_population(research, tier, start, end).iloc[0]
    scatter = sample.dropna(subset=[x, "label_open_post_20"]).reset_index(drop=True)
    st.caption(f"{tier} · 样本外信号日 {str(population.first_day)[:10]} 至 {str(population.last_day)[:10]} · "
               f"范围内 {int(population.selected):,} 条，确定性抽样 {len(sample):,} 条（最多1,200） · "
               f"散点可绘制 {len(scatter):,} 条，其余 {len(sample)-len(scatter):,} 条缺少轴值。抽样不代表完整分布。")
    st.caption("模型预测分数是未来价格收益的估计；纵轴是事后可观察价格收益。点击或框选散点可筛选下表，点击空白清除选区。")
    with detail("抽样预测分数分布"):
        fig = px.histogram(sample, x="xgb", nbins=40, labels=LABELS)
        fig.update_xaxes(tickformat=".0%")
        fig.update_yaxes(title="抽样记录数")
        chart(research, fig, "scores")
    fig = px.scatter(scatter.assign(row=scatter.index), x=x, y="label_open_post_20",
                     hover_data={"stock_code": True, "trade_date": "|%Y-%m-%d", "xgb_rank": True,
                                 x: ":,.2f" if x == "amount_cny" else ":.2%", "label_open_post_20": ":.2%"}, custom_data=["row"],
                     labels=LABELS, render_mode="svg", color_discrete_sequence=["#3377BB"])
    fig.update_traces(marker=dict(size=7, opacity=.65))
    fig.update_yaxes(tickformat=".0%")
    fig.update_xaxes(tickformat=",.0f" if x == "amount_cny" else ".0%")
    points = chart(research, fig, "model_scatter", select=True)
    selected = scatter.iloc[sorted({int(point["customdata"][0]) for point in points})] if points else sample
    st.write(f"记录数 {len(selected):,} · 可观察 {selected.label_open_post_20.count():,} · "
             f"平均可观察价格收益 {percent(selected.label_open_post_20.mean())}")
    st.caption("表格为当前抽样或点选记录；未选择时保留缺失标签记录。CSV 导出同一组记录的完整字段。")
    row = table(research, selected, "scatter_rows", select=True, export=True)
    open_stock(row, "model_stock")
