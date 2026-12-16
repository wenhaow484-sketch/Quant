"""One URL vocabulary. Bookmarks contain only public ids, dates and display choices."""

from __future__ import annotations

import streamlit as st

from ui.report_layout import normalize_page
from ui.view_state import select

FACTOR_VIEWS = {"admission": "单因子准入", "formulas": "行情因子与公式", "financial": "财务与冻结因子目录"}
LAB_VIEWS = {
    "directory": "实验目录与模型回测",
    "published": "正式发布与对比",
    "capacity": "容量感知与中性化组合",
    "trends": "股票趋势与多因子",
}
DETAILS = {"model": "模型研究", "account": "历史回测"}


# Keep persisted choices and shared URLs stable when the visible labels change.
SHORT_TITLES = {
    "admission": "单因子准入",
    "formulas": "行情公式",
    "financial": "财务与冻结",
    "directory": "实验",
    "published": "发布对比",
    "capacity": "容量组合",
    "trends": "股票趋势",
}


def workspace_tabs(store, page):
    if page == "因子研究":
        views, scope, field, label, force = FACTOR_VIEWS, "library", "domain", "因子库视图", "_factor_view"
    else:
        views, scope, field, label, force = LAB_VIEWS, "directory", "mode", "实验区视图", "_lab_mode"
    codes = {name: code for code, name in views.items()}

    def navigate(name):
        # Both the URL and the selected radio must win over an in-flight history restore.
        st.session_state[force] = name
        sync(page, view=codes[name])

    with st.container(key=scope + "_views", width="content"):
        choice = select(
            store,
            scope,
            field,
            label,
            codes,
            kind="radio",
            labeler=lambda name: SHORT_TITLES[codes[name]],
            label_visibility="collapsed",
            force=st.session_state.pop(force, None),
            on_select=navigate,
        )
    route = codes[choice]
    if st.query_params.get("view") != route:
        sync(page, view=route)
    return route


def url(page, **fields):
    return {
        "page": normalize_page(page),
        **{key: str(value) for key, value in fields.items() if value is not None and value != ""},
    }


def sync(page, **fields):
    target = url(page, **fields)
    if st.query_params.to_dict() != target:
        st.query_params.from_dict(target)
    st.session_state["_route_url"] = target


def within_page(**fields):
    current = st.query_params.to_dict()
    page = current.pop("page", st.session_state.get("workbench_page", "今日决策"))
    sync(page, **(current | fields))


def parse(params, default="今日决策"):
    raw = params.get("page", default)
    view = params.get("view")
    page = normalize_page(raw, view)
    state = {}
    route = page
    link = None
    if raw in ("模型研究", "历史回测"):
        return (raw, params.get("result")), state
    if page == "今日决策":
        strategy = "low_amount_closing_v1" if view == "closing-picks" else params.get("strategy")
        if strategy:
            state["today_selected_strategy"] = strategy
    elif page == "因子研究" and view in FACTOR_VIEWS:
        state["_factor_view"] = FACTOR_VIEWS[view]
    elif page == "实验与回测":
        link = params.get("result") or params.get("experiment")
        if view in DETAILS:
            route = DETAILS[view]
        elif view in LAB_VIEWS:
            state.update(_lab_mode=LAB_VIEWS[view], _clear_lab_active=True)
        elif params.get("tab") in ("overview", "edit", "history"):
            state["lab_pending_tab"] = params["tab"]
    return (route, link), state


def restore(params, previous):
    route, state = parse(params, previous)
    for key in (
        "lab_detail",
        "_open_result",
        "_cov_link_checked",
        "today_selected_strategy",
        "_clear_lab_active",
        "_lab_mode",
        "_factor_view",
        "_minute_basis",
        "lab_pending_tab",
    ):
        st.session_state.pop(key, None)
    st.session_state.update(state)
    st.session_state["_route_url"] = params
    return route


def initial_selection(key, param, options):
    value = st.query_params.get(param)
    if key not in st.session_state and value in options:
        st.session_state[key] = value
