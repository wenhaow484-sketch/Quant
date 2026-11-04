"""Overview and audit pages."""
import pandas as pd
import plotly.express as px
import streamlit as st

from ui.components import (PAGES, chart, context, field, jump, note_target, open_stock, paged,
                           stock_input, table)
from ui.data import PAGE_SIZE
from ui.research_views import ANOMALIES, QUALITY, anomalies, monthly_details, monthly_quality, stock_events


def overview(research, catalog, workspace):
    st.header(PAGES[0])
    a, b, c, d = st.columns(4)
    a.metric("候选验收月份", research.history["completed_count"])
    b.metric("候选证券日", f"{research.history['total_security_days']:,}")
    c.metric("历史代码", research.audit["codes"] if research.audit else "未知")
    d.metric("身份键", research.audit["identities"] if research.audit else "未知")
    st.caption(f"{research.start} 至 {research.end} · 部分身份键沿用证券代码。")
    a, b, c = st.columns(3)
    a.metric("模型清单", len(catalog.models))
    b.metric("冻结回测清单", len(catalog.reviews))
    c.metric("身份警报", research.audit["warnings"] if research.audit else "未知")
    if research.screen:
        st.caption(f"交易所名录日期竞争代码 {research.screen['codes_with_competing_dates']} · 保留待核口径")
    st.warning("候选研究数据 · research_ready=false。市场全集、历史到达时间、竞价成交和实际退市回收仍有限制。")
    month = research.months[-1]
    st.write(f"所选来源最近分区 {month}")
    st.code(f"Core {research.core(month)['publication_id']}\nMart {research.mart_refs[month].sha256}", language=None)
    if st.button("查看证券身份警报"):
        jump(PAGES[1], anomaly="证券身份警报")
    if st.button("查看冻结实验"):
        jump(PAGES[3])
    st.subheader("最近保存的研究成果")
    saved = sorted((item for kind in ("view", "note", "draft") for item in workspace.list(kind)),
                   key=lambda row: row["updated"], reverse=True)[:8]
    if saved:
        st.dataframe(pd.DataFrame(saved)[["name", "updated"]], hide_index=True)
    else:
        st.caption("用户工作区暂无研究记录。")
    if st.button("打开研究工作区"):
        jump(PAGES[5])


def quality(research, start, end):
    st.header(PAGES[1])
    data = monthly_quality(research)
    periods = research.periods(start, end)
    data = data[data.period.isin(periods)]
    rates = {key: value for key, value in QUALITY.items() if value not in ("identity", "lifecycle")}
    counts = {key: value for key, value in QUALITY.items() if value in ("identity", "lifecycle")}
    picked = None
    for group, fmt, title in ((rates, ".2%", "月度覆盖与有效率"), (counts, ".0f", "月度异常计数")):
        melted = data.rename(columns={v: k for k, v in group.items()}).melt(
            id_vars="period", value_vars=list(group), var_name="指标", value_name="值").dropna()
        if melted.empty:
            st.caption(f"{title}暂无来源。")
            continue
        fig = px.scatter(melted, x="period", y="指标", color="值", custom_data=["period"],
                         title=title, range_color=[0, 1] if fmt == ".2%" else None)
        fig.update_traces(marker=dict(symbol="square", size=13),
                          hovertemplate="%{x} · %{y} · %{marker.color:" + fmt + "}<extra></extra>")
        fig.update_layout(height=110 + 44 * len(group), xaxis=dict(type="category", dtick=max(1, len(periods)//18)))
        points = chart(research, fig, f"quality_{fmt}", select=True)
        if points:
            point = points[0]["customdata"][0]
            state_key = f"last_heat_{fmt}"
            if context().get(state_key) != point:
                picked = point
                context()[state_key] = point
        else:
            context().pop(f"last_heat_{fmt}", None)
    if picked in periods:
        context()["quality_month"] = picked
    month = field("quality_month", st.selectbox, "钻取月份", periods[-1], options=periods)
    with st.expander("月度 Core、Mart 与质量验收", expanded=True):
        st.json(monthly_details(research, month), expanded=1)
    table(research, data, "quality", export=True)
    code = stock_input("quality_stock")
    if code:
        table(research, stock_events(research, code), "quality_events", export=True)
        if st.button(f"打开 {code} 个股诊断"):
            jump(PAGES[4], stock=code)
    if not research.audit:
        st.info("所选数据版本缺少对应的身份审计。")
        return
    kinds = [*ANOMALIES, "交易所名录日期竞争"] if research.screen else list(ANOMALIES)
    kind = field("anomaly", st.selectbox, "异常类别", kinds[0], options=kinds)
    records = paged(lambda page: anomalies(research, kind, month, code, page, PAGE_SIZE), "anomalies")
    if not records.empty:
        screen = kind == "交易所名录日期竞争"
        records = records.assign(source_version=(research.screen_ref if screen else research.audit_ref).sha256,
                                 review_status="日期口径待核" if screen else "冻结审计记录")
    row = table(research, records, "anomalies", select=True, export=True)
    if row is not None:
        if "stock_code" in row:
            open_stock(row, "audit_stock")
        if st.button("记录该异常的研究备注"):
            note_target("quality", f"{kind} · {month} · {row.to_json(date_format='iso')}", research)
            jump(PAGES[5])
