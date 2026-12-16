"""A short, explicit edit for the displayed record. Widget and route identities remain IDs."""

import streamlit as st


@st.dialog("修改名称", on_dismiss="rerun")
def _edit(kind, identity, current, save):
    with st.form("edit_display_name_" + identity):
        name = st.text_input(kind + "名称", value=current, max_chars=100, placeholder="输入新名称")
        confirm, cancel = st.columns(2)
        submit = confirm.form_submit_button("保存名称", type="primary")
        discard = cancel.form_submit_button("取消")
    if discard:
        st.rerun()
    if submit:
        try:
            save(name)
        except ValueError as exc:
            st.error(str(exc))
        else:
            st.rerun()


def rename_button(host, kind, identity, current, save):
    label = "改名" if kind in ("训练版本", "回测账户") else kind + "改名"
    if host.button(
        label,
        key="rename_btn_" + kind + "_" + identity,
        help="修改" + kind + "名称",
        icon=":material/edit:",
        type="tertiary",
    ):
        _edit(kind, kind + "_" + identity, current, save)
