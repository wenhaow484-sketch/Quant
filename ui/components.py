"""Streamlit navigation, shared filter state, and presentation helpers."""
from datetime import date
import hashlib
import json

import pandas as pd
import plotly.express as px
import streamlit as st

from ui.data import PAGE_SIZE, stock_code


PAGES = ("研究总览", "数据质量中心", "模型研究中心", "策略回测实验室", "个股诊断中心", "研究记录与实验管理")


def context():
    return st.session_state.setdefault("research_context", {"page": PAGES[0]})


def field(name, widget, label, default, *, options=None, clear=(), **kwargs):
    values = context()
    value = values.get(name, default)
    if options is not None:
        if widget == st.multiselect:
            value = [item for item in value if item in options]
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


def range_input(research):
    default = (research.start, research.end)
    saved = context().get("dates", default)
    if not all(isinstance(d, date) and research.start <= d <= research.end for d in saved):
        context()["dates"] = default
    selected = field("dates", st.sidebar.date_input, "展示日期", default,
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
    st.caption(" · ".join(f"{key} {digest[:12]}" for key, digest in research.provenance.items()))


def chart(research, fig, key, *, select=False):
    source_caption(research)
    if select:
        fig.update_layout(clickmode="event+select")
    # A changed source, filter, or trace resets the previous selection.
    token = hashlib.sha256((repr(research.provenance) + fig.to_json()).encode()).hexdigest()[:16]
    event = st.plotly_chart(fig, key=f"{key}_{token}", on_select="rerun" if select else "ignore",
                            config={"displaylogo": False, "scrollZoom": True})
    return event.selection.points if select else []


def lines(research, data, x, y, key, **kwargs):
    if not data.empty:
        chart(research, px.line(data, x=x, y=y, **kwargs), key)


def table(research, data, key, *, select=False, export=False):
    if data.empty:
        st.info("所选条件下暂无记录。")
        return None
    source_caption(research)
    # Hash rows independently of the full browser rendering.
    signature = hashlib.sha256(
        (repr(research.provenance) + data.to_json(date_format="iso", orient="split")).encode()
    ).hexdigest()[:16]
    result = st.dataframe(data, hide_index=True, key=f"table_{key}_{signature}",
                          on_select="rerun" if select else "ignore", selection_mode="single-row",
                          column_config={column: st.column_config.LinkColumn(column) for column in
                                         ("source", "source_2") if column in data})
    if export:
        out = data.copy()
        for name, digest in research.provenance.items():
            out[f"version_{name}"] = digest
        st.download_button("导出当前表格 CSV", out.to_csv(index=False).encode("utf-8-sig"),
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
    if values["page"] not in PAGES:
        raise ValueError("保存的研究页面不可用")
    if "dates" in values:
        values["dates"] = tuple(date.fromisoformat(day) for day in values["dates"])
    for key in ("cycle", "inspect_day"):
        if values.get(key):
            values[key] = date.fromisoformat(values[key])
    for key in ("cost", "fill", "last_nav_point"):
        if key in values:
            values[key] = tuple(values[key])
    st.session_state["research_context"] = values


def iso_day(value):
    return pd.Timestamp(value).date()
