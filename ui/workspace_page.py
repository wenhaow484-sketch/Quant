"""Private notes, saved views, and inert experiment drafts."""
from datetime import date

import streamlit as st

from ui.backtest import COST_FIELDS, FILL_FIELDS, STRATEGIES
from ui.components import PAGES, context, detail, field, restore_context, summary
from ui.presentation import value_label
from ui.workspace import validate_draft


def draft_form(research, start, end, initial):
    available = list(research.review["backtest"])
    strategy = st.selectbox("草稿策略", available, index=available.index(initial.get("strategy", available[-1])),
                            format_func=STRATEGIES.get)
    a, b, c = st.columns(3)
    top_n = a.number_input("草稿 TopN", 1, 1000, int(initial.get("top_n", 4)))
    hold = b.number_input("草稿持仓市场日", 1, 252, int(initial.get("hold_days", research.review["hold_market_days"])))
    phase = c.number_input("草稿相位", 0, 20, int(initial.get("phase", 0)))
    start = st.date_input("拟运行起日", date.fromisoformat(initial["start"]) if "start" in initial else start,
                          min_value=research.start, max_value=research.end)
    end = st.date_input("拟运行止日", date.fromisoformat(initial["end"]) if "end" in initial else end,
                        min_value=research.start, max_value=research.end)
    limits = {
        "commission": ("佣金比例", .1, .0001), "minimum": ("最低佣金（元）", 1000., 1.),
        "stamp": ("印花税比例", .1, .0001), "slippage": ("滑点比例", .1, .0001),
        "liquidity": ("成交量占比上限", 1., .0001), "limit_buffer": ("涨跌停缓冲比例", .2, .001),
    }
    columns = st.columns(3)
    settings = {}
    st.caption("成本比例按小数填写，例如 0.0003 表示 0.03%。最低佣金以人民币元填写。保存只登记方案，不执行计算。")
    for index, key in enumerate(COST_FIELDS + FILL_FIELDS):
        label, maximum, step = limits[key]
        value = float(initial.get(key, research.review["execution"]["base"][key]))
        settings[key] = columns[index % 3].number_input(label, 0., maximum, value, step=step, format="%.4f")
    st.caption(f"当前草稿 · 佣金 {settings['commission']:.2%} · 印花税 {settings['stamp']:.2%} · "
               f"滑点 {settings['slippage']:.2%} · 成交量上限 {settings['liquidity']:.2%}")
    hypothesis = st.text_area("研究假设与备注", initial.get("hypothesis", ""), max_chars=4000)
    return dict(versions=research.provenance, strategy=strategy, top_n=int(top_n), hold_days=int(hold),
                phase=int(phase), start=start.isoformat(), end=end.isoformat(), hypothesis=hypothesis, **settings)


def workspace_page(research, workspace, start, end):
    st.header(PAGES[5])
    summary("**把研究进度保存在本机。** 备注记录判断，常用视图保存页面与筛选，实验草稿登记待验证的研究假设。",
            "个人记录独立于行情和冻结实验，可编辑或删除。保存草稿不会训练模型或运行回测。")
    kinds = {"note": "研究备注", "view": "常用视图", "draft": "实验草稿"}
    kind = field("record_kind", st.radio, "记录类别", "note", options=list(kinds),
                 format_func=kinds.get, horizontal=True)
    entries = {item["id"]: item for item in workspace.list(kind)}
    st.caption(f"已保存 {len(entries)} 条{kinds[kind]}。选择「新建」新增，选择已有名称进行查看、修改或删除。")
    chosen = st.selectbox("本地记录", ["", *entries], format_func=lambda key: entries[key]["name"] if key else "新建",
                          key=f"record_{kind}")
    current = entries.get(chosen, {})
    payload = current.get("payload", {})
    if kind == "view":
        if not current:
            st.info("在目标页面使用侧栏「保存当前视图」。")
            return
        st.write(f"**{current['name']}** · {payload.get('page', '研究页面')} · "
                 f"{value_label('strategy', payload.get('strategy', 'xgb'))}")
        if payload.get("dates"):
            st.caption("展示日期 " + " 至 ".join(payload["dates"]))
        st.caption("恢复后将返回保存时的页面、数据版本和筛选条件。可在侧栏更新该视图。")
        with detail("视图全部筛选与版本", technical=True):
            st.json(payload, expanded=1)
        if st.button("恢复此视图"):
            restore_context(payload)
            st.session_state["restored_view"] = {"id": current["id"], "name": current["name"]}
            st.rerun()
    editing_allowed = kind != "draft" or (research is not None and research.review is not None
                         and (not payload or payload.get("versions") == research.provenance))
    if not editing_allowed:
        st.info("此草稿需切换到记录中的发布版本后才能编辑。")
        if payload:
            with detail("草稿版本与原始配置", technical=True):
                st.json(payload, expanded=1)
    else:
        with st.form(f"record_form_{kind}_{chosen}"):
            name = st.text_input("名称", current.get("name", ""), max_chars=100)
            if kind == "note":
                default_target = {"kind": "model", "id": research.model_ref.sha256, "versions": research.provenance} if research else {
                    "kind": "general", "id": "personal", "versions": {}}
                target = payload.get("target") or context().get("note_target") or default_target
                kind_name = {"stock": "股票", "trade": "模拟交易", "model": "模型实验", "quality": "质量异常", "general": "个人研究"}.get(target["kind"], target["kind"])
                st.caption(f"备注对象 · {kind_name}" + (f" {target['id']}" if target["kind"] == "stock" else "（保留原始来源与版本）"))
                with detail("备注对象与版本", technical=True):
                    st.json(target, expanded=False)
                body = st.text_area("个人研究备注", payload.get("body", ""), max_chars=4000)
            elif kind == "draft":
                initial = payload or context().get("pending_draft", {})
                if initial.get("versions") != research.provenance:
                    initial = {}
                draft = draft_form(research, start, end, initial)
            save = st.form_submit_button("保存记录")
        if save:
            if kind == "note":
                if not body.strip():
                    raise ValueError("请输入备注内容")
                payload = {"target": target, "body": body}
            elif kind == "draft":
                payload = validate_draft(draft, research)
            workspace.save(kind, name, payload, chosen or None)
            if kind == "draft":
                context().pop("pending_draft", None)
            st.rerun()
    if current and st.checkbox("确认删除此个人记录", key=f"confirm_{kind}_{chosen}"):
        if st.button("删除记录"):
            workspace.delete(kind, chosen)
            if st.session_state.get("restored_view", {}).get("id") == chosen:
                st.session_state.pop("restored_view", None)
            st.rerun()
