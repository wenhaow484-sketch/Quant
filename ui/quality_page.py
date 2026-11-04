"""Overview and audit pages."""
import pandas as pd
import plotly.express as px
import streamlit as st

from ui.components import (PAGES, chart, context, field, jump, note_target, open_stock, paged,
                           stock_input, table, summary, detail)
from ui.presentation import HELP, label, percent, value_label
from ui.data import PAGE_SIZE
from ui.research_views import ANOMALIES, QUALITY, anomalies, monthly_details, monthly_quality, stock_events


def overview(research, catalog, workspace):
    st.header(PAGES[0])
    summary(f"**已完成 {research.history['completed_count']} 个月候选数据整理，可继续检验模型与交易风险。** "
            f"本机保存了 {len(catalog.models)} 份模型清单和 {len(catalog.reviews)} 份回测清单。",
            "数据覆盖与验收反映本版本候选范围；正式研究准入仍未通过。下方项目概况使用完整数据版本，不随日期裁剪。")
    a, b, c, d = st.columns(4)
    a.metric("候选验收月份", research.history["completed_count"])
    b.metric("候选证券日", f"{research.history['total_security_days']:,}", help=HELP["candidate_days"])
    c.metric("历史代码", research.audit["codes"] if research.audit else "未知")
    d.metric("身份键", research.audit["identities"] if research.audit else "未知")
    st.caption(f"{research.start} 至 {research.end} · 部分身份键沿用证券代码。")
    a, b, c = st.columns(3)
    a.metric("模型清单", len(catalog.models))
    b.metric("冻结回测清单", len(catalog.reviews))
    c.metric("身份警报", research.audit["warnings"] if research.audit else "未知")
    if research.screen:
        st.caption(f"交易所名录日期竞争代码 {research.screen['codes_with_competing_dates']} · 保留待核口径")
    month = research.months[-1]
    st.subheader("从一个研究问题开始")
    a, b, c = st.columns(3)
    if a.button("查看证券身份警报", width="stretch"):
        jump(PAGES[1], anomaly="证券身份警报")
    if b.button("查看冻结实验", width="stretch"):
        jump(PAGES[3])
    if c.button("查看模型预测表现", width="stretch"):
        jump(PAGES[2])
    from ui.research_views import prediction_days
    daily = prediction_days(research, "test", research.start, research.end)
    if not daily.empty and "xgb_rank_ic" in daily:
        score = daily.xgb_rank_ic.mean()
        st.subheader("当前模型研究进展")
        a, b = st.columns([1, 2])
        a.metric("样本外日均 RankIC", f"{score:.3f}" if pd.notna(score) else "未知", help=HELP["rank_ic"])
        b.write("已保存预测排序诊断、Top4 模拟账户与逐笔亏损归因。可从模型排序表现追踪到成交受阻及退市锁仓。")
        st.caption(f"完整测试期内有 {daily.xgb_rank_ic.count():,} 个有效日。相关性描述排序关系，不能替代账户收益和可成交性检验。")
    st.subheader("最近保存的研究成果")
    saved = sorted((item for kind in ("view", "note", "draft") for item in workspace.list(kind)),
                   key=lambda row: row["updated"], reverse=True)[:8]
    if saved:
        table(research, pd.DataFrame(saved)[["name", "updated"]], "recent_records")
    else:
        st.caption("用户工作区暂无研究记录。")
    if st.button("打开研究工作区"):
        jump(PAGES[5])
    with detail("最近分区与发布来源", technical=True):
        st.write(f"最近分区 {month}")
        st.code(f"Core {research.core(month)['publication_id']}\nMart {research.mart_refs[month].sha256}", language=None)


def quality(research, start, end):
    st.header(PAGES[1])
    data = monthly_quality(research)
    periods = research.periods(start, end)
    data = data[data.period.isin(periods)]
    if data.empty:
        st.info("所选区间没有月度验收记录。")
        return
    minimum = data[["plain", "post_open", "post_close", "st", "suspended"]].min().min()
    summary(f"**所选 {len(data)} 个月的五项基础覆盖率，最低月度值为 {percent(minimum)}。** "
            "先检查覆盖，再查看收益标签和身份异常。",
            "分母为本版本各月候选证券日，特征与标签有效率的分母为该月 Mart 行数。100%覆盖不代表历史全市场完整。")
    a, b, c = st.columns(3)
    a.metric("基础覆盖最低月度值", percent(minimum), help=HELP["candidate_days"])
    b.metric("标签有效率最低月份", percent(data.label.min()), help=HELP["label"])
    c.metric("身份警报记录数", f"{int(data.identity.sum()):,}", help="所选月份警报行数之和；同一证券可能在多日重复出现。")
    st.subheader("月份与质量指标")
    st.caption("点击色块查看该月详情。覆盖率越高颜色越深，异常数越多颜色越深；缺少审计来源的格子不填零。")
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
                         title=title, range_color=[0, 1] if fmt == ".2%" else [0, max(1, melted["值"].max())],
                         color_continuous_scale="Teal" if fmt == ".2%" else "Oranges")
        fig.update_traces(marker=dict(symbol="square", size=12),
                          hovertemplate="%{x} · %{y} · %{marker.color:" + fmt + "}<extra></extra>")
        fig.update_layout(height=135 + 36 * len(group),
                          coloraxis_colorbar=dict(title="覆盖率" if fmt == ".2%" else "记录数", tickformat=fmt),
                          xaxis=dict(type="category", tickangle=-45, dtick=max(1, len(periods)//15), title="月份"),
                          yaxis_title="")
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
    details = monthly_details(research, month)
    labels = details["labels"]
    st.write(f"**{month} 月度验收** · 候选证券日 {details['candidate_days']:,} · "
             f"20日收益标签有效 {labels['valid']:,} / {labels['rows']:,} 条（{percent(labels['valid']/labels['rows'])}）")
    reasons = pd.DataFrame([{"收益标签状态": value_label("label_open_post_status_20", reason), "记录数": count}
                           for reason, count in labels["status_counts"].items()])
    st.caption("缺少后续月份或未来交易日时，收益尚不可观察；停牌等状态则限制价格观察。各类按冻结标签状态列示，缺失不等于亏损。")
    table(research, reasons, "quality_label_reasons", export=True)
    with detail("逐月覆盖率与有效率"):
        table(research, data, "quality", export=True)
    with detail("月度 Core、Mart 与质量验收", technical=True):
        st.json(details, expanded=1)
    st.subheader("证券身份与异常钻取")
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
    st.caption("异常记录用于核查，不自动判断证券相同或准入通过。个人备注不改变审计结论。")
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
