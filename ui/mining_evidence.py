"""Present the locked factor decision, alternative horizons and daily evidence."""
from quant_core.workbench.scores import daily_factor
import pandas as pd
import streamlit as st

from quant_core.mining_stats import stability
from ui.report_layout import esc, section


PHASES = {'screen': '筛选', 'confirm': '确认', 'validation': '后续验证', 'historical': '历史评价'}


def date_range(span):
    start, end = span
    if start.endswith('-01-01') and end.endswith('-12-31'):
        return start[:4] if start[:4] == end[:4] else f'{start[:4]}–{end[:4]}'
    return f'{start[:7]} 至 {end[:7]}'


def dual_pass(record, threshold):
    return bool(record and all(pd.notna(record.get(k)) and record[k] > threshold for k in ('ic', 'rank_ic')))


def metric(value, threshold):
    if pd.isna(value):
        return '—'
    # Near the gate preserve the actual side of the strict comparison in the display.
    if value != threshold and round(value, 5) == threshold:
        return str(value)
    return f'{value:.5f}' if abs(value - threshold) < 0.0001 else f'{value:.4f}'


def evidence_table(columns, rows):
    headers = ''.join(f'<th scope="col">{esc(c)}</th>' for c in columns)
    body = []
    for title, note, numbers, state, kind, chosen in rows:
        label = f'<small>{esc(note)}</small>' if note else ''
        cells = ''.join(f'<td>{esc(n)}</td>' for n in numbers)
        body.append(f'<tr class="{"chosen" if chosen else ""}"><th scope="row">{esc(title)}{label}</th>'
                    f'{cells}<td><span class="verdict {kind}">{esc(state)}</span></td></tr>')
    st.html(f'<table class="evidence-table"><thead><tr>{headers}</tr></thead><tbody>'
            + ''.join(body) + '</tbody></table>')


def decision(rec, follow, key, status_label, compared, comparison_issue=''):
    item = rec['factors'][key]
    protocol = rec['protocol']
    threshold = protocol['threshold']
    h = item['horizon']
    status = item['status']
    kind = 'pass' if status == 'admitted' else 'miss' if status in ('screen_failed', 'confirm_failed') else ''
    horizon_label = '锁定预测' if key in rec['locked'] else '筛选候选期限'
    st.html(f'<article class="factor-focus"><header><h3>{esc(item["name"])}</h3>'
            f'<span class="verdict {kind}">{esc(status_label)}</span></header>'
            f'<p>{horizon_label} {h} 个交易日 · 原始收益率<br>收盘算分，从下一交易日开盘到再过 {h} 个交易日的开盘。</p></article>')
    spans = {stage: protocol[stage] for stage in ('screen', 'confirm')} | follow.get('periods', {})
    records = {stage: item[stage] for stage in ('screen', 'confirm')}
    records.update({s: values.get(key) for s, values in follow.get('summary', {}).items()})
    rows = []
    for stage, span in spans.items():
        point = records.get(stage)
        values = [metric((point or {}).get(k), threshold) for k in ('ic', 'rank_ic')]
        if not point:
            state, tone = ('未进入确认' if stage == 'confirm' else '未观察'), ''
        elif '—' in values:
            state, tone = '样本不足', ''
        else:
            state, tone = ('双过线', 'pass') if dual_pass(point, threshold) else ('未过线', 'miss')
        rows.append((PHASES[stage], date_range(span), values, state, tone, False))
    section('各阶段表现', f'入库看筛选和确认 · 两项均须 > {threshold:g}')
    evidence_table(['阶段', '日均 IC', '日均 RankIC', '结果'], rows)
    with st.expander("计算方法与研究假设", key="definition_"+key, on_change="rerun") as definition:
        if definition.open:
            from ui.factor_explanation import show_explanation
            show_explanation(key,item)
    with st.expander("预测期限对照 · "+date_range(protocol['screen']), key="horizons_"+key, on_change="rerun") as periods:
        if periods.open:
            _horizons(rec, key, h, threshold, compared, comparison_issue)
    return spans, records


def _horizons(rec, key, h, threshold, compared, comparison_issue):
    cells = sorted((c for c in rec['screen_cells'] if c['factor'] == key), key=lambda c: c['horizon'])
    rows = []
    accounts = compared.get('accounts', [])
    for cell in cells:
        chosen = cell['horizon'] == h
        locked = key in rec['locked']
        selected = ('锁定' if locked else '筛选最优') if chosen else '—'
        values = [metric(cell.get(k), threshold) for k in ('ic', 'rank_ic')]
        matching = sum(a['horizon'] == cell['horizon'] for a in accounts)
        values.append(f'{matching} 个账户' if matching else '来源待核' if comparison_issue else '未发布')
        rows.append((f'{cell["horizon"]} 日', '', values, selected, 'pass' if chosen and locked else '', chosen))
    evidence_table(['未来收益', '筛选 IC', '筛选 RankIC', '同研究扣费对照', '期限选择'], rows)
    st.caption('期限按筛选 IC 与 RankIC 的较低值择优，同分选短期限。账户数涵盖该研究同期限的所有评分方法和持仓组合；各账户实际使用的因子见训练版本。')


def daily_evidence(reader, rec, follow, key, spans, records):
    item = rec['factors'][key]
    stages = [s for s in spans if records.get(s)]
    if not stages:
        st.info('这个因子尚无逐日证据。')
        return
    scope = f'{rec["study"]}_{key}'
    stage = st.radio('证据区间', stages, index=stages.index('confirm') if 'confirm' in stages else 0,
                     format_func=lambda s: PHASES[s] + ' · ' + date_range(spans[s]), horizontal=True, key='mining_period_'+scope)
    selected = item['horizon']
    if stage == 'screen':
        horizons = sorted(c['horizon'] for c in rec['screen_cells'] if c['factor'] == key)
        h = st.selectbox('收益期限', horizons, index=horizons.index(selected), format_func=lambda n: f'{n} 日',
                         key='mining_h_'+scope)
    else:
        h = selected
    after = stage in follow.get('summary', {})
    path = reader.file(follow['daily'] if after else rec['daily'])
    table = daily_factor(path,key,stage,h)
    if table.empty:
        st.info('该区间与期限尚无已成熟的有效数据。')
        return
    st.caption(f'{PHASES[stage]}期 · {h} 日收益 · {date_range(spans[stage])} · '
               f'日均 IC {metric(table.ic.mean(), rec["protocol"]["threshold"])} · '
               f'日均 RankIC {metric(table.rank_ic.mean(), rec["protocol"]["threshold"])}')
    if after:
        stats = records[stage]['stability']
    elif h == selected:
        stats = item[stage+'_stability']
    else:
        stats = stability(table)
    if stats:
        st.write(f'正 IC 月份 {stats["positive_ic_months"]}/{stats["months"]}　·　'
                 f'正 RankIC 月份 {stats["positive_rank_months"]}/{stats["months"]}')
    metrics = table.set_index('date')[['ic', 'rank_ic']].rename(columns={'ic': 'IC', 'rank_ic': 'RankIC'})
    st.markdown('**60 个交易日滚动均值**')
    st.caption('每个点分别平均最近 60 个交易日的 IC 和 RankIC。窗口里满 60 个有效值才显示。')
    rolling = metrics.rolling(60, min_periods=60).mean()
    if rolling.notna().any().any():
        st.line_chart(rolling, color=['#155b49', '#4f7087'], x_label='信号交易日', y_label='相关系数')
    else:
        st.info('这段数据还无法组成完整的 60 日窗口，可展开查看逐日值。')
    yearly = table.groupby(table.date.dt.year).agg(IC=('ic', 'mean'), RankIC=('rank_ic', 'mean'),
                                                  有效日=('ic', 'count'), 有效配对=('pairs', 'sum'))
    section('逐年样本')
    st.caption('有效日是能算出 IC 的交易日。一只股票在一天同时有分数和完整未来收益，计一个有效配对。')
    st.dataframe(yearly.rename_axis('年份'), width='stretch', column_config={
        '有效日': st.column_config.NumberColumn('有效日（天）', format='%d'),
        '有效配对': st.column_config.NumberColumn('有效配对（股票·日）', format='localized')})
    if stats:
        def bounds(values):
            return '样本不足' if values[0] is None else f'[{values[0]:.4f}, {values[1]:.4f}]'
        st.caption(f'42 日分块 95% 区间　IC {bounds(stats["ic_ci"])}　·　RankIC {bounds(stats["rank_ic_ci"])}')
    with st.expander('逐日 IC 与 RankIC'):
        st.line_chart(metrics, color=['#155b49', '#4f7087'])
        st.dataframe(table.rename(columns={'date':'信号日','ic':'IC','rank_ic':'RankIC','pairs':'有效配对'}),
                     hide_index=True, width='stretch')
