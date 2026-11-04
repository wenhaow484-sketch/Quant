"""Model diagnostics and linked equity inspection."""
from datetime import date
from calendar import monthrange
import pandas as pd
import plotly.express as px
import streamlit as st

from ui.components import (PAGES, chart, jump, field, lines, note_target, open_stock, paged, stock_input, table)
from ui.backtest import STRATEGIES
from ui.data import PAGE_SIZE
from ui.research_views import prediction_days, sample_volatility, test_rank_start, topn_repeats, topn_sample


def model_page(research, start, end):
    st.header(PAGES[2])
    model_ref = research.model_file("model.ubj", "model_sha256")
    spec = research.model["spec"]
    st.write(f"{research.model['kind']} · 目标 {spec['target']}")
    st.caption(f"训练 [{spec['train_start'][:10]}, {spec['validation_start'][:10]}) · "
               f"验证至 {spec['test_start'][:10]} · 测试至 {spec['test_end'][:10]}（右开，按计划入场日）")
    st.write("特征 " + "、".join(spec["feature_columns"]))
    st.code(f"模型 SHA-256 {model_ref.sha256}", language=None)
    if st.button("记录模型备注"):
        note_target("model", research.model_ref.sha256, research)
        jump(PAGES[5])
    if research.review and st.button("打开该模型的冻结回测"):
        jump(PAGES[3], strategy="xgb")

    st.subheader("冻结逐日预测指标")
    stage = field("model_stage", st.selectbox, "数据段", "test", options=["validation", "test"])
    metric = field("model_metric", st.selectbox, "指标", "rank_ic",
                   options=["ic", "rank_ic", "q1_return", "q2_return", "q3_return", "q4_return", "q5_return"])
    available = list(STRATEGIES) if research.review else ["xgb", "momentum"]
    compare = field("model_compare", st.multiselect, "预测比较", ["xgb", "momentum"],
                    options=available, format_func=STRATEGIES.get)
    daily = prediction_days(research, stage, start, end)
    if not daily.empty and compare:
        selected = {f"{name}_{metric}": STRATEGIES[name] for name in compare}
        data = daily[["trade_date", "decision_year", *selected]].rename(columns=selected)
        lines(research, data, "trade_date", list(selected.values()), "prediction")
        yearly = data.groupby("decision_year", as_index=False)[list(selected.values())].mean()
        table(research, yearly, "prediction_year", export=True)
        with st.expander("逐日统计"):
            table(research, data, "prediction_days", export=True)
    if not research.review:
        st.info("所选模型暂无兼容的排名重放清单。")
        return

    st.subheader("TopN 报价收益诊断")
    st.caption("按预测排名入组后检查未来20日可观察价格收益。组合模拟在策略回测实验室单独展示。")
    tier = field("tier", st.selectbox, "排名组", "Top4", options=["Top4", "Top10", "Top20", "Top50", "Q1"])
    if research.attribution:
        st.caption("冻结分布摘要使用完整测试区间。下方逐日图与散点使用顶部展示日期。")
        for part, label in (("tiers", "尾部收益、波动与成交额"), ("boards", "板块"),
                            ("missing", "缺失标签原因"), ("concentration", "重复入选")):
            with st.expander(label, expanded=part == "tiers"):
                data = research.query(part, "SELECT * FROM read_parquet(?) WHERE tier=?",
                                      [research.output("attribution", part)], parameters=(tier,))
                table(research, data, f"topn_{part}", export=True)
        data = research.query("tier_days", """
            SELECT * FROM read_parquet(?) WHERE tier=? AND trade_date BETWEEN ? AND ? ORDER BY trade_date
            """, [research.output("attribution", "tier_days")], parameters=(tier, start, end))
        lines(research, data, "trade_date", "quote", "topn_days")
        with st.expander("候选因子诊断 · 完整测试期"):
            for part in ("factors", "factor_months", "factor_correlations", "factor_extremes"):
                data = research.query(part, "SELECT * FROM read_parquet(?)",
                                      [research.output("attribution", part)])
                if part == "factor_correlations":
                    lines(research, data, "trade_date", list(data.columns[1:]), part)
                else:
                    table(research, data, part, export=True)
    if field("show_repeats", st.checkbox, "查询逐股入选次数", False):
        code = stock_input("repeat_stock", "重复入选证券代码")
        repeats = paged(lambda page: topn_repeats(research, tier, start, end, code, page, PAGE_SIZE),
                        "topn_repeats")
        row = table(research, repeats, "topn_repeats", select=True, export=True)
        open_stock(row, "repeated_stock")
    st.caption("散点最多展示1,200条确定性抽样。选中点后，下表及统计使用所选样本。")
    x = field("scatter_x", st.selectbox, "散点横轴", "xgb",
              options=["xgb", "amount_cny", "realized_vol"])
    if x == "realized_vol":
        periods = [period for period in research.periods(max(start, test_rank_start(research)), end)
                   if research.ranks(date.fromisoformat(f"{period}-01"), date.fromisoformat(f"{period}-01"))]
        if not periods:
            st.info("该范围暂无排名分区。")
            return
        period = field("scatter_month", st.selectbox, "波动率散点月份", periods[-1], options=periods)
        first = date.fromisoformat(f"{period}-01")
        last = first.replace(day=monthrange(first.year, first.month)[1])
        sample = topn_sample(research, tier, max(start, first), min(end, last))
        if not sample.empty:
            sample = sample_volatility(research, sample, period)
    else:
        sample = topn_sample(research, tier, start, end)
    if sample.empty:
        st.info("该范围没有已保存的测试期排名。")
        return
    chart(research, px.histogram(sample, x="xgb", nbins=40, title="预测分数 · 排名组抽样"), "scores")
    scatter = sample.dropna(subset=[x, "label_open_post_20"]).reset_index(drop=True)
    points = chart(research, px.scatter(
        scatter.assign(row=scatter.index), x=x, y="label_open_post_20",
        hover_data=["stock_code", "trade_date", "xgb_rank"], custom_data=["row"], render_mode="svg"),
        "model_scatter", select=True)
    selected = scatter.iloc[sorted({int(point["customdata"][0]) for point in points})] if points else sample
    st.write(f"记录数 {len(selected):,} · 可观察 {selected.label_open_post_20.count():,} · "
             f"均值 {selected.label_open_post_20.mean():.2%}" if selected.label_open_post_20.notna().any()
             else f"记录数 {len(selected):,} · 可观察收益为空")
    row = table(research, selected, "scatter_rows", select=True, export=True)
    open_stock(row, "model_stock")
