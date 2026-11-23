"""Release-scoped comparison of the daily cross-sectional factor statistics."""
import streamlit as st

from ui.mining_evidence import PHASES, date_range, dual_pass, metric
from ui.report_layout import ASSETS
from ui.view_state import select, text_field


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


def comparison_list(store, ref, rec, follow, snapshot, open_factor, *, restore=False):
    scope = 'mining_compare/' + ref['sha256']
    spans = {s: rec['protocol'][s] for s in ('screen', 'confirm')} | follow.get('periods', {})
    with st.container(key='factor_compare_filters'):
        filter_slot = st.container()
        left, right = st.columns([1.4, 1])
        with left:
            query = text_field(store, scope, 'query', '查找因子', placeholder='输入因子名称').strip().casefold()
        stage = select(store, scope, 'stage', '比较区间', spans, default='confirm', host=right,
                       labeler=lambda s: PHASES[s] + ' · ' + date_range(spans[s]))
        rows = catalog_rows(rec, follow, stage)
        labels = {k: f'{name} {sum(k in row["groups"] for row in rows)}' for k, name in FILTERS.items()}
        if not {'validation', 'historical'} <= spans.keys():
            labels['later'] = FILTERS['later'] + ' · 未完整观察'
        category = select(store, scope, 'category', '准入状态', labels, default='admitted',
                          labeler=labels.get, kind='radio', host=filter_slot, label_visibility='collapsed')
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
                                snapshot=snapshot, restore=restore), on_selection_change=choose)
