"""Explicit draft, preview and publication actions for user-defined market factors."""

import streamlit as st
from ui.stock_notes import stock_frame
from ui.navigation import within_page

from quant_core.formula_service import (
    validated_compile_formula,
    validated_preview_formula,
    validated_publish_formula,
)
from quant_core.market_formula import FIELDS, FUNCTIONS
from quant_core.market_formula_store import load_draft, save_draft
from ui.market_factors import market_cards, selected_market
from ui.report_layout import count, grid_table
from quant_core.workbench.reports import SOURCE_ERRORS


EXAMPLE = "rank(close_post / lag(close_post, 20) - 1)"
JOB_STATES = {"registered": "已登记", "running": "计算中", "complete": "已完成",
              "failed": "失败", "requires_migration": "待登记新版"}


def formula_editor(settings, view):
    # Widget keys expire when the history panel replaces the editor. Keep the
    # working copy in this session only, including deliberately cleared text.
    draft = st.session_state.get("_formula_inputs")
    if draft is None:
        draft = load_draft() or {}
        draft["expression"] = draft.get("expression") or EXAMPLE
    raw_name = st.text_input("因子名称", value=draft.get("name", ""), max_chars=80, key="market_formula_name")
    expression = st.text_area("行情因子公式", value=draft["expression"], max_chars=512,
                              key="market_formula_expression", height=96)
    name = raw_name.strip()
    with st.expander("可用字段与函数", key="formula_help", on_change="rerun") as help_box:
        if help_box.open:
            grid_table([dict(key=k, meaning=v) for k, v in FIELDS.items()], [("key", "字段"), ("meaning", "含义")])
            grid_table([dict(key=k, meaning=v) for k, v in FUNCTIONS.items()], [("key", "函数"), ("meaning", "计算口径")])
    months = sorted(view.parts) if view else []
    index = months.index(draft["month"]) if draft.get("month") in months else 0
    month = st.selectbox("公式预览月份", months, index=index, disabled=not months, key="market_formula_month")
    st.session_state["_formula_inputs"] = {
        "name": raw_name, "expression": expression, "month": month,
        "release": view.reference["sha256"] if view else draft.get("release"),
    }
    save_col, preview_col, publish_col = st.columns(3, gap="small")
    save = save_col.button("保存公式草稿", width="stretch")
    preview = preview_col.button("预览所选月份", width="stretch", disabled=not month)
    publish = publish_col.button("登记并计算全期", width="stretch", disabled=not months)
    token = (view.reference["sha256"] if view else "", month, expression)
    try:
        if save:
            save_draft(name, expression)
            st.success("公式草稿已保存。")
        if preview:
            st.session_state.pop("market_formula_preview",None)
            compiled = validated_compile_formula(expression)
            frame = validated_preview_formula(settings, view.reference, expression, month)
            candidate = frame.loc[frame.entry_candidate]
            st.session_state.market_formula_preview = dict(
                token=token, sample=frame.head(100), total=len(frame), eligible=len(candidate),
                valid=int(candidate.value.notna().sum()), lookback=compiled.lookback)
        if publish:
            st.session_state.pop("market_formula_registered",None)
            record = validated_publish_formula(settings, view.reference, name, expression)
            st.session_state.market_formula_registered = ((token[0],name,expression), record["definition"]["sha256"])
            st.rerun()
    except SOURCE_ERRORS as exc:
        st.error("公式操作未完成 · " + str(exc))
    result = st.session_state.get("market_formula_preview")
    if result and result["token"] == token:
        st.write(f"{month} 预览 · 全部 {count(result['total'])} 个证券日，可入池 {count(result['eligible'])} 个，"
                 f"池内有效 {count(result['valid'])} 个。公式向前读取 {result['lookback']} 个交易日。")
        st.dataframe(stock_frame(result["sample"].rename(columns={"security_id": "证券身份", "stock_code": "证券代码",
                     "trade_date": "交易日", "entry_candidate": "当日可入池", "value": "因子值",
                     "status": "计算状态"})), hide_index=True, width="stretch")
    registered = st.session_state.get("market_formula_registered")
    if registered and registered[0] == (token[0],name,expression):
        st.success("已登记公式版本 · " + registered[1])


def market_library(settings):
    if st.query_params.get("panel") == "history":
        if st.button("← 返回行情公式", key="back_to_formula"):
            within_page(panel=None)
            st.rerun()
        _history(settings)
        return
    initial = st.session_state.get("_formula_inputs", {}).get("release")
    view = selected_market(settings, "library", initial=initial)
    formula_editor(settings, view)
    if view:
        with st.expander(f"已发布行情因子 · {len(view.parts)} 个月", key="market_directory", on_change="rerun") as directory:
            if directory.open:
                market_cards(view)
        with st.expander(f"已登记公式 · {len(view.formulas)}", key="formula_versions", on_change="rerun") as versions:
            if versions.open:
                _formula_versions(view)
    if st.button("历史行情覆盖与早期验收", key="history_evidence"):
        within_page(panel="history")
        st.rerun()


def _history(settings):
    from quant_core.infra.publication import PublicationReader
    from ui.early_history import show_early_history
    from ui.market_factors import market_quality
    from quant_core.workbench.reports import source_issue

    market_quality(settings)
    try:
        show_early_history(PublicationReader(settings), "quality")
    except SOURCE_ERRORS as exc:
        st.warning("早期行情来源待核 · " + source_issue(exc))


def _formula_versions(view):
    st.button("刷新公式任务状态")
    if not view.formulas:
        st.caption("当前行情版本尚无已登记公式。")
    else:
        for key, record in view.formulas.items():
            sha = record["definition"]["sha256"]
            state = JOB_STATES.get(record["state"], record["state"])
            with st.expander(f"{record['name']} · {sha[:12]} · {state}"):
                st.code(record["expression"], language=None)
                st.write(f"已发布 {len(record['months'])} / {len(view.parts)} 个月。")
                st.caption("公式定义 SHA-256 · " + sha)
                if record.get("error"):
                    st.error("任务未完成 · " + str(record["error"]))
