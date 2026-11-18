"""Historical, cost-inclusive accounts. Index choice only affects the comparator."""

from functools import partial

import streamlit as st

from ui.report_layout import component, grid_table, heading, pct, section, statistics
from ui.record_names import rename_button
from ui.report_sources import Archive, BENCHMARKS, SOURCE_ERRORS, account, benchmark, source_issue
from quant_core.lab_store import LabStore
from ui.lab_results import LabArchive
from ui.study_catalog import Catalog, FROZEN, study_meta, study_picker
from ui.view_state import disclosure, saved, select, user_change, widget_key


@st.fragment
def ledger_curve(store,scope,data):
    key=widget_key(scope,'curve')
    def pin():
        value=st.session_state[key].selection
        if isinstance(value,dict) and value.get('account')==data['account']:
            dates={r['date'] for r in data['rows']}
            if all(value.get(k) in dates for k in ('date','start','end')) and value['start']<=value['end']:
                user_change(store,scope,selection=value)
    component('equity_curve')(key=key,on_selection_change=pin,
        data=data|dict(viewKey=key,selection=saved(store,scope).get('selection')))


def backtest_page(settings):
    heading('历史回测', '在成本后净值曲线上选一天，查看该账户的收盘持仓和成交。')
    store = LabStore(settings)
    catalog = Catalog(store)
    target = catalog.target(st.session_state.pop('_open_result', None))
    with st.container(key='account_controls'):
        groups = st.container()
        a,b,c,d = st.columns([1.2,1.3,1.4,.55])
        study = study_picker(catalog, 'backtest', target, host=a, group_host=groups)
        if not study:
            return
        scope = 'backtest/' + study
        archive = Archive(settings, study) if study in FROZEN else None
        models = ({k:k + ' · XGBoost · 20 日' for k in archive.cells}
                  if archive else catalog.model_entries(study))
        if not models:
            study_meta(catalog, study)
            st.info('此实验还没有已发布的回测账户。')
            return
        mid = select(store, scope, 'model', '训练版本', models, labeler=models.get, force=target.get('model'),
                     host=b, mutable_labels=True)
        scope += '/' + mid
        item = None
        if archive:
            cell = mid
            key = f'frozen/{study}/{cell}'
            contract = archive.plan.backtest
            labels = {key:f'持仓 {contract.max_positions} 只 · {contract.initial_cash/10000:g} 万元 · 基础成本'}
        else:
            labels = catalog.account_labels(study, mid)
        key = select(store, scope, 'account', '模型账户', labels, labeler=labels.get, force=target.get('link'),
                     host=c, mutable_labels=True)
        if not archive:
            entry = catalog.accounts[key]
            item = entry['item']
            rename_button(c, '回测账户', key, entry['name'], partial(store.rename_account, entry['run'], entry['case_index']))
            archive = LabArchive(settings,item)
            cell = item['account']['model']
        phase = select(store, scope + '/' + key, 'phase', '相位', archive.plan.phases, host=d)
        meta, bench = st.columns([2,1],vertical_alignment='center')
        with meta:
            study_meta(catalog, study, mid)
        choice = select(store, scope + '/' + key, 'benchmark', '价格指数基准', BENCHMARKS, host=bench)
        if st.query_params.get('result') and st.query_params['result'] != key:
            st.query_params.from_dict({'page':'历史回测','result':key})
    rows, stats, phases, issues = account(archive, cell, phase)
    index = None
    if BENCHMARKS[choice]:
        try:
            index = benchmark(archive.reader, [r['date'] for r in rows], BENCHMARKS[choice])
        except SOURCE_ERRORS as exc:
            st.warning('基准曲线待核 · ' + source_issue(exc))
    gap = stats['total_return'] - (index[-1] - 1) if index is not None else None
    period = rows[0]['date'] + ' — ' + rows[-1]['date']
    costs='基础成本'
    if item:
        p=item['spec']
        costs='分段费率' if p['segments'] else '固定费率'
        st.caption('所属运行 · '+catalog.runs[entry['run']]['name'])
        st.caption(f"期初资金 {p['initial_cash']:,.2f} 元 · 最多 {p['positions']} 只 · 持有 {p['hold']} 日 · 间隔 {p['interval']} 日")
        with disclosure(store,scope+'/'+key,'costs_open','查看本账户费用'):
            for r in [dict(date='基础费率',**p['fees']),*p['segments']]:
                st.write(f"{r['date']} · 佣金万分之 {r['commission']*10000:g}，最低 {r['minimum']:g} 元 · 卖出印花税万分之 {r['stamp']*10000:g} · 滑点 {r['slippage']*10000:g} 基点")
    section('净值与持仓', period + ' · '+costs+' · ' + str(len(rows)) + ' 个交易日')
    statistics(
        [
            ('累计收益', pct(stats['total_return'])),
            ('年化收益', pct(stats['annualized_return'])),
            ('最大回撤', pct(stats['max_drawdown'])),
            ('相对基准收益差（百分点）', f'{gap*100:+.2f}' if gap is not None else '—'),
        ]
    )
    account_id = archive.cells[cell][2] + ':' + cell + ':base:' + str(phase)
    chart_scope = scope + '/' + key + '/' + str(phase)
    ledger_curve(store,chart_scope,dict(account=account_id,name=cell+' · 成本后净值',
                                       rows=rows,index=index,benchmark=choice,issues=issues))
    st.caption('净值以期初资金为 1。价格指数以账户首日开盘为 1，按各交易日收盘估值，不含红利再投资。')
    if item:
        from ui.selection_attribution import show_attribution,show_study_comparison
        show_attribution(archive.reader,item['account'],phase,key)
        show_study_comparison(archive.reader,study,key,item['account']['end'])
    section('账户评价', period)
    grid_table(
        [
            dict(
                vol=pct(stats['volatility']),
                sharpe=f"{stats['sharpe']:.3f}" if stats['sharpe'] is not None and stats['sharpe']==stats['sharpe'] else '—',
                turn=f"{stats['turnover']:.2f} 倍",
                fees=f"{stats['fees']:,.2f}",
                slip=f"{stats['slippage']:,.2f}",
                hold=pct(stats['mean_invested_weight']),
                locked=stats['locked_days'],
                empty=int(stats['empty_days']),
            )
        ],
        [
            ('vol', '年化波动'),
            ('sharpe', '夏普'),
            ('turn', '期间换手'),
            ('fees', '交易费用（元）'),
            ('slip', '滑点（元）'),
            ('hold', '平均持仓比例'),
            ('locked', '锁仓天数'),
            ('empty', '空仓天数'),
        ],
    )
    with disclosure(store,scope+'/'+key,'phases_open','查看全部 ' + str(len(phases)) + ' 个相位'):
        grid_table(
            [
                dict(
                    phase=r.phase,
                    ret=pct(r.total_return),
                    ann=pct(r.annualized_return),
                    mdd=pct(r.max_drawdown),
                    sharpe=f'{r.sharpe:.3f}' if r.sharpe is not None and r.sharpe==r.sharpe else '—',
                    hold=pct(r.mean_invested_weight),
                    cost=f'{r.costs:,.0f}',
                )
                for r in phases.itertuples()
            ],
            [
                ('phase', '相位'),
                ('ret', '累计收益'),
                ('ann', '年化收益'),
                ('mdd', '最大回撤'),
                ('sharpe', '夏普'),
                ('hold', '平均持仓'),
                ('cost', '费用和滑点（元）'),
            ],
        )
    st.caption('冻结账户 ' + archive.cells[cell][2][:12] + ' · 仅展示历史模拟结果。')
