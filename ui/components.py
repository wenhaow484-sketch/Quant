"""Streamlit navigation, shared filter state, and presentation helpers."""
from datetime import date
import hashlib
import json

import pandas as pd
import plotly.express as px
import streamlit as st

from ui.data import PAGE_SIZE, stock_code
from ui.presentation import (CORE_COLUMNS, HELP, LABELS, MONEY, QUANTILES, STRATEGIES,
                             export_csv, is_percent, label, table_values, translate_hover)


PAGES = ("研究总览", "数据质量中心", "模型研究中心", "策略回测实验室", "个股诊断中心", "研究记录与实验管理")
WORKFLOW_PAGES = ("研究任务", "因子登记与诊断", "新版实验与组合", "CSMAR 财报年龄对照", "财务与规模风格")


def context():
    return st.session_state.setdefault("research_context", {"page": PAGES[0]})


def professional():
    return context().get("mode", "simple") == "professional"


def detail(title, *, technical=False):
    return st.expander(title, expanded=professional() and not technical)


def summary(text, limit=""):
    with st.container(border=True):
        st.markdown(text)
        if limit:
            st.caption(limit)


def apply_style():
    st.markdown("""<style>
        .block-container {padding-top:2rem; padding-bottom:2rem; max-width:1480px;}
        h1 {font-size:1.65rem !important;} h2 {font-size:1.45rem !important;}
        h3 {font-size:1.1rem !important;}
        [data-testid="stMetricValue"] {font-size:1.65rem;}
        [data-testid="stMetricLabel"] {font-size:.9rem;}
        [data-testid="stSidebar"] .block-container {padding-top:1.5rem;}
        [data-testid="stVerticalBlock"] {gap:.8rem;}
    </style>""", unsafe_allow_html=True)


def field(name, widget, label, default, *, options=None, clear=(), **kwargs):
    values = context()
    value = values.get(name, default)
    if options is not None:
        if getattr(widget, "__name__", "") == "multiselect":
            value = [item for item in value if item in options]
            kwargs.setdefault("placeholder", "请选择")
        elif value not in options:
            value = default
        kwargs["options"] = options
    key = f"widget_{name}"
    if key not in st.session_state or st.session_state[key] != value:
        st.session_state[key] = value
    def remember():
        context()[name] = st.session_state[key]
        for dependent in clear:
            context().pop(dependent, None)

    value = widget(label, key=key, on_change=remember, **kwargs)
    values[name] = value
    return value


def jump(page, **updates):
    context().update(page=page, **updates)
    st.rerun()


def range_input(research, widget=st.sidebar.date_input):
    default = (research.start, research.end)
    saved = context().get("dates", default)
    if not all(isinstance(d, date) and research.start <= d <= research.end for d in saved):
        context()["dates"] = default
    selected = field("dates", widget, "展示日期", default,
                     min_value=research.start, max_value=research.end)
    if len(selected) != 2:
        st.info("选择完整的起止日期。")
        st.stop()
    return selected


def stock_input(key="stock", label="证券代码", default=""):
    value = field(key, st.text_input, label, default, placeholder="例如 600811.SH", max_chars=12)
    if not value.strip():
        return ""
    return stock_code(value)


def source_caption(research):
    """One source inspector per page, after the primary research flow."""
    with detail("技术来源与金融口径", technical=True):
        st.caption("图表、表格和导出共用以下版本。CSV 保留原字段、原始数值和完整版本哈希；模式切换只改变展示。")
        st.json(research.provenance)
        st.dataframe(pd.DataFrame([vars(ref) for ref in sorted(research.used, key=lambda ref: ref.path)]),
                     hide_index=True)
        st.dataframe(pd.DataFrame([{"原字段": key, "中文名称": value,
                                    "说明": HELP.get(key, "")} for key, value in LABELS.items()]), hide_index=True)


def chart(research, fig, key, *, select=False):
    fig.update_layout(height=fig.layout.height or 370, font=dict(size=13),
                      margin=dict(l=12, r=20, t=45, b=25),
                      legend=dict(title_text="", orientation="h", y=1.04, x=0),
                      meta={"versions": research.provenance})
    for axis in fig.select_xaxes():
        date_axis = axis.title.text in ("date", "trade_date", "日期", "交易日期", "信号日期", "事件生效日")
        if axis.title.text:
            axis.title.text = label(axis.title.text)
        if axis.type == "date" or date_axis:
            axis.tickformat = axis.tickformat or "%Y-%m"
    # Subplot axes can infer dates without an authored title (e.g. a candlestick chart).
    if any(getattr(trace, "type", "") == "candlestick" for trace in fig.data):
        fig.update_xaxes(tickformat="%Y-%m")
    for axis in fig.select_yaxes():
        name = axis.title.text
        if name:
            axis.title.text = label(name)
            if is_percent(name):
                axis.tickformat = ".0%"
            elif name in MONEY or "人民币元" in name:
                axis.tickformat = ",.2f"
        axis.zeroline = True
    colors = dict(zip(STRATEGIES, ("#3377BB", "#B77D20", "#178A83", "#8B6CB0", "#738299")))
    colors.update({STRATEGIES[name]: color for name, color in list(colors.items())})
    for trace in fig.data:
        name = trace.name
        if name in colors:
            trace.name = STRATEGIES.get(name, name)
            if trace.type in ("scatter", "scattergl"):
                trace.line.color = colors[name]
                trace.marker.color = colors[name]
        elif name:
            trace.name = label(name)
        if getattr(trace, "hovertemplate", None):
            trace.hovertemplate = translate_hover(trace.hovertemplate)
    if select:
        fig.update_layout(clickmode="event+select")
    # A changed source, filter, or trace resets the previous selection.
    token = hashlib.sha256((repr(research.provenance) + fig.to_json()).encode()).hexdigest()[:16]
    event = st.plotly_chart(fig, key=f"{key}_{token}", on_select="rerun" if select else "ignore",
                            config={"displaylogo": False, "scrollZoom": True})
    return event.selection.points if select else []


def lines(research, data, x, y, key, **kwargs):
    if not data.empty:
        fig = px.line(data, x=x, y=y, **kwargs)
        if not isinstance(y, str):
            fig.update_yaxes(title="相关系数" if key == "factor_correlations" else "指标值")
        if isinstance(y, str) and is_percent(y):
            fig.update_yaxes(tickformat=".0%")
            fig.update_traces(hovertemplate=f"%{{x|%Y-%m-%d}}<br>{label(y)} %{{y:.2%}}<extra>%{{fullData.name}}</extra>")
        chart(research, fig, key)


def table(research, data, key, *, select=False, export=False, formats=None):
    if data.empty:
        st.info("所选条件下暂无记录。")
        return None
    # Hash rows independently of the full browser rendering.
    signature = hashlib.sha256(
        (repr(research.provenance) + data.to_json(date_format="iso", orient="split")).encode()
    ).hexdigest()[:16]
    display = table_values(data)
    config = {}
    for column in display:
        title = label(column)
        help_text = HELP.get(column)
        if column in QUANTILES:
            title = QUANTILES[column][0] + "分位数"
        if column == "post_open" and "ordinary_open" in display:
            title = "后复权开盘价（元）"
        if column == "observed" and pd.api.types.is_bool_dtype(display[column]):
            title = "收益可观察"
        if column in ("source", "source_2"):
            config[column] = st.column_config.LinkColumn(title, display_text="查看证据")
        elif pd.api.types.is_datetime64_any_dtype(display[column]):
            config[column] = st.column_config.DateColumn(title, help=help_text, format="YYYY-MM-DD")
        elif pd.api.types.is_numeric_dtype(display[column]) and not pd.api.types.is_bool_dtype(display[column]):
            fmt = (formats or {}).get(column)
            if not fmt:
                fmt = "percent" if is_percent(column) else ("%,.2f" if column in MONEY else None)
                if column == "post_open" and "ordinary_open" in display:
                    fmt = "%.4f"
            config[column] = st.column_config.NumberColumn(title, help=help_text, format=fmt)
        else:
            config[column] = st.column_config.Column(title, help=help_text)
    preferred = CORE_COLUMNS.get(key, [c for c in display if c not in
                                     ("source_version", "security_id", "version", "previous_date")][:8])
    order = list(display) if professional() else [c for c in preferred if c in display]
    result = st.dataframe(display, hide_index=True, key=f"table_{key}_{signature}",
                          column_order=order, width="stretch",
                          on_select="rerun" if select else "ignore", selection_mode="single-row",
                          column_config=config)
    if export:
        st.download_button("导出当前表格 CSV", export_csv(data, research.provenance),
                           f"{key}.csv", mime="text/csv", key=f"export_{key}")
    if select and result.selection.rows:
        index = result.selection.rows[0]
        if 0 <= index < len(data):
            return data.iloc[index]
    return None


def paged(fetch, key):
    page = max(0, int(context().get(f"page_{key}", 0)))
    data = fetch(page)
    if page and data.empty:
        page = 0
        data = fetch(page)
    context()[f"page_{key}"] = page
    left, middle, right = st.columns([1, 1, 4])
    if left.button("上一页", key=f"prev_{key}", disabled=page == 0):
        context()[f"page_{key}"] = page - 1
        st.rerun()
    if middle.button("下一页", key=f"next_{key}", disabled=len(data) <= PAGE_SIZE):
        context()[f"page_{key}"] = page + 1
        st.rerun()
    right.caption(f"第 {page + 1} 页 · 每页 {PAGE_SIZE} 行")
    return data.head(PAGE_SIZE)


def open_stock(row, key):
    if row is not None and st.button(f"诊断 {row.stock_code}", key=key):
        updates = {"stock": row.stock_code}
        if "strategy" in row:
            updates.update(strategy=row.strategy, phase=int(row.phase), stock_section="模拟交易")
        if "scenario" in row:
            updates["stock_scenario"] = row.scenario
        jump(PAGES[4], **updates)


def note_target(target_type, identifier, research):
    context()["note_target"] = dict(kind=target_type, id=identifier, versions=research.provenance)


def save_context():
    return json.loads(json.dumps(context(), default=lambda value: value.isoformat()))


def restore_context(payload):
    values = payload.copy()
    if values["page"] not in PAGES + WORKFLOW_PAGES:
        raise ValueError("保存的研究页面不可用")
    if "dates" in values:
        values["dates"] = tuple(date.fromisoformat(day) for day in values["dates"])
    for key in ("cycle", "inspect_day", "workflow_start", "workflow_end"):
        if values.get(key):
            values[key] = date.fromisoformat(values[key])
    for key in ("cost", "fill", "last_nav_point"):
        if key in values:
            values[key] = tuple(values[key])
    st.session_state["research_context"] = values


def iso_day(value):
    return pd.Timestamp(value).date()
