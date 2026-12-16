"""Release-scoped comparison of the daily cross-sectional factor statistics."""
import streamlit as st

from ui.mining_evidence import PHASES, date_range, dual_pass, metric
from ui.report_layout import ASSETS
from ui.view_state import select, text_field, widget_key
from ui.navigation import within_page,initial_selection


FILTERS = {
    'all': '全部', 'admitted': '已入库', 'later': '后续两段都过线',
    'failed': '未过线', 'duplicate': '重复', 'insufficient': '证据不足',
}
STATUS_SHORT = {
    'admitted': '已入库', 'screen_failed': '筛选未过线', 'confirm_failed': '确认未过线',
    'duplicate': '重复', 'insufficient': '证据不足',
}


def later_result(key, follow, threshold):
    failed = []
    observed = 0
    for phase in ('validation', 'historical'):
        span = follow.get('periods', {}).get(phase)
        point = follow.get('summary', {}).get(phase, {}).get(key) or {}
        if span and all(point.get(k) is not None for k in ('ic', 'rank_ic')):
            observed += 1
            if not dual_pass(point, threshold):
                failed.append(date_range(span))
    if failed:
        return 'miss', '否', '、'.join(failed) + ' 未过线'
    if observed == 2:
        return 'pass', '是', '两段均过线'
    return 'unknown', '未观察' if not observed else '部分已观察', ''


def catalog_rows(rec, follow, stage):
    rows = []
    threshold = rec['protocol']['threshold']
    for key, item in rec['factors'].items():
        point = (item.get(stage) if stage in ('screen', 'confirm') else
                 follow.get('summary', {}).get(stage, {}).get(key)) or {}
        ic, rank = point.get('ic'), point.get('rank_ic')
        tone, result, reason = later_result(key, follow, threshold)
        groups = ['all', 'failed' if item['status'] in ('screen_failed', 'confirm_failed') else item['status']]
        if tone == 'pass':
            groups.append('later')
        rows.append(dict(key=key, name=item['name'], status=STATUS_SHORT[item['status']],
                         horizon=item['horizon'] if key in rec['locked'] else None, groups=groups,
                         ic=ic, rank=rank, floor=min(ic, rank) if ic is not None and rank is not None else None,
                         icText=metric(ic, threshold), rankText=metric(rank, threshold),
                         tone=tone, result=result, reason=reason))
    return rows


def _side_by_side(selected,spans,rec,follow,by_key,ref):
    import pandas as pd
    threshold=rec["protocol"]["threshold"]
    compared={}
    periods=set()
    for key in selected:
        row=by_key[key]
        periods.add(row["horizon"])
        values={"固定期限":f"{row['horizon']} 日" if row["horizon"] else "未锁定",
                "准入结论":row["status"],"后续两段都过线":row["result"]}
        for stage in spans:
            point=(rec["factors"][key].get(stage) if stage in ("screen","confirm")
                   else follow.get("summary",{}).get(stage,{}).get(key)) or {}
            values[PHASES[stage]+" · IC / RankIC"]=(metric(point.get("ic"),threshold)+" / "+
                                                        metric(point.get("rank_ic"),threshold))
        compared[row["name"]+" · "+key]=values
    st.caption(f"准入发布 {ref['sha256'][:12]} · 缺少观测以横线表示，历史验证不能替代新样本。")
    if len(periods)>1 or None in periods:
        st.warning("收益期限不同或未锁定，请分期限查看。")
    st.dataframe(pd.DataFrame(compared),width="stretch")
    st.caption(" · ".join(f"{PHASES[k]} {date_range(span)}" for k,span in spans.items()))


def comparison_list(store, ref, rec, follow, snapshot, open_factor, *, restore=False):
    scope = 'mining_compare/' + ref['sha256']
    spans = {s: rec['protocol'][s] for s in ('screen', 'confirm')} | follow.get('periods', {})
    with st.container(key='factor_compare_filters'):
        left, middle, right, compare = st.columns([1.15, 1, 1.35, 1.35], gap="small")
        with left:
            query = text_field(store, scope, "query", "查找因子", placeholder="查找因子",
                               label_visibility="collapsed").strip().casefold()
        initial_selection(widget_key(scope, "stage"), "stage", spans)
        stage = select(store, scope, "stage", "比较区间", spans, default="confirm", host=right,
                       labeler=lambda s: PHASES[s] + " · " + date_range(spans[s]), label_visibility="collapsed")
        rows = catalog_rows(rec, follow, stage)
        labels = {k: f'{name} {sum(k in row["groups"] for row in rows)}' for k, name in FILTERS.items()}
        if not {"validation", "historical"} <= spans.keys():
            labels["later"] = FILTERS["later"] + " · 未完整观察"
        initial_selection(widget_key(scope, "category"), "filter", labels)
        category = select(store, scope, "category", "准入状态", labels, default="admitted",
                          labeler=labels.get, host=middle, label_visibility="collapsed")
        by_key = {r["key"]: r for r in rows}
        requested = st.query_params.get("compare", "").split(",")
        defaults = list(dict.fromkeys(k for k in requested if k in by_key))[:4]
        selected = compare.multiselect("并排比较因子", list(by_key), default=defaults,
                                       format_func=lambda k: by_key[k]["name"], max_selections=4,
                                       key="compare_choices_"+ref["sha256"], placeholder="并排比较因子",
                                       label_visibility="collapsed")
    within_page(stage=stage,filter=category,compare=",".join(selected))
    if selected:
        _side_by_side(selected,spans,rec,follow,by_key,ref)
    chosen = [r for r in rows if category in r['groups'] and query in r['name'].casefold()]
    if not chosen:
        st.info('没有匹配的因子。可以清空搜索或调整准入状态。')
        return
    widget = 'mining_table_' + ref['sha256']
    keys = {row['key'] for row in chosen}

    def choose():
        event = st.session_state[widget].selection
        if isinstance(event, dict) and event.get('key') in keys:
            open_factor(event)

    table = st.components.v2.component(
        'quant_factor_compare', html='<div class="mount"></div>',
        css=(ASSETS / 'factor_compare.css').read_text(encoding='utf-8'),
        js=(ASSETS / 'factor_compare.js').read_text(encoding='utf-8'))
    table(key=widget, data=dict(rows=chosen, phase=PHASES[stage], years=date_range(spans[stage]),
                                category=category, snapshot=snapshot, restore=restore), on_selection_change=choose)
