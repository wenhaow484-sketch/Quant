"""Historical, cost-inclusive accounts. Index choice only affects the comparator."""

from functools import partial
from math import isfinite

import streamlit as st

from ui.report_layout import component, facts, grid_table, heading, pct, statistics
from ui.record_names import rename_button
from quant_core.workbench.reports import Archive, BENCHMARKS, SOURCE_ERRORS, account, benchmark, source_issue
from quant_core.lab_store import LabStore
from ui.lab_results import LabArchive
from ui.components import research_evidence
from quant_core.workbench.studies import capacity_label
from ui.study_catalog import FROZEN, study_issues, study_meta, study_picker
from ui.view_state import disclosure, saved, select, user_change, widget_key
from quant_core.stock_names import annotate,names_for_display


@st.fragment
def ledger_curve(store,scope,data):
    key=widget_key(scope,'curve')
    names = names_for_display(store.settings)
    codes = {item['code'] for row in data['rows'] for side in ('holdings','orders') for item in (row.get(side) or [])}
    stock_labels = {code:annotate(code,names) for code in sorted(codes)}
    def pin():
        value=st.session_state[key].selection
        if isinstance(value,dict) and value.get('account')==data['account']:
            dates={r['date'] for r in data['rows']}
            if all(value.get(k) in dates for k in ('date','start','end')) and value['start']<=value['end']:
                user_change(store,scope,selection=value)
    component('equity_curve')(key=key,on_selection_change=pin,
        data=data|dict(stockLabels=stock_labels,viewKey=key,selection=saved(store,scope).get('selection')))


def backtest_page(settings,*,context=None,catalog=None):
    if not context:
        heading('历史回测', '在成本后净值曲线上选一天，查看该账户的收盘持仓和成交。')
    from ui.study_catalog import cached_catalog

    store = LabStore(settings)
    catalog = catalog or cached_catalog(store)
    target = context or catalog.target(st.session_state.pop('_open_result', None))
    with st.container(key='account_controls'):
        if context:
            study = target['study']
        else:
            groups = st.container()
            a,b,c = st.columns([1.2,1.3,1.4])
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
        mid = target['model'] if context else select(store, scope, 'model', '训练版本', models, labeler=models.get, force=target.get('model'),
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
        if context:
            key = target['link']
        else:
            key = select(store,scope,'account','模型账户',labels,labeler=labels.get,force=target.get('link'),
                         host=c,mutable_labels=True)
        if key in catalog.rank_accounts:
            from ui.rank_exit_history import report, show_ledger
            entry = catalog.rank_accounts[key]
            if 'account' in entry:
                from quant_core.infra.publication import PublicationReader
                model = catalog.models[mid]
                show_ledger(PublicationReader(settings),entry['account'],title=model['name']+' · 每日四股账户',
                            score_label=model['prediction']['name']+'分数')
            else:
                report(settings,entry['rule'])
            return
        if context:
            custom = catalog.accounts.get(key,{}).get('name')
            heading(custom or labels[key], '回测账户')
        if not archive:
            entry = catalog.accounts[key]
            item = entry['item']
            archive = LabArchive(settings,item)
            cell = item['account']['model']
        phase_col, bench, manage = st.columns([2,2,1],vertical_alignment='bottom')
        phase = select(store, scope + '/' + key, 'phase', '调仓起点', archive.plan.phases, host=phase_col,
                       help='0 代表从第一个可调仓日开始，1 代表推迟一个交易日。净值、持仓和费用随起点切换。')
        choice = select(store, scope + '/' + key, 'benchmark', '价格指数基准', BENCHMARKS, host=bench)
        if item:
            rename_button(manage, '回测账户', key, entry['name'], partial(store.rename_account, entry['run'], entry['case_index']))
        study_issues(catalog,study)
        if st.query_params.get('result') and st.query_params['result'] != key:
            st.query_params.from_dict({'page':'实验与回测','view':'account','result':key})
    rows, stats, phases, issues = account(archive, cell, phase)
    index = None
    if BENCHMARKS[choice]:
        try:
            index = benchmark(archive.reader, [r['date'] for r in rows], BENCHMARKS[choice])
        except SOURCE_ERRORS as exc:
            st.warning('基准曲线待核 · ' + source_issue(exc))
    gap = stats['total_return'] - (index[-1] - 1) if index is not None else None
    period = rows[0]['date'] + ' — ' + rows[-1]['date']
    returns = phases.total_return
    complete = returns.notna().all() and all(isfinite(v) for v in returns)
    reference = archive.cells[cell][2]
    contract = archive.plan.backtest
    research_evidence(version=f"净值 {reference[:12]}" if item else f"冻结发布 {reference[:12]}",
                      sample=f"{period} · {len(rows)} 日", capacity=capacity_label(contract.record()),
                      benchmark=choice if index is not None else "未选择" if not BENCHMARKS[choice] else "数据待核",
                      mode="历史回测")
    statistics(
        [
            (f'起点 {phase} · 扣费后累计收益', pct(stats['total_return'])),
            ('全部起点 · 扣费收益中位数', pct(returns.median()) if complete else '待核'),
            ('最大回撤', pct(stats['max_drawdown'])),
            ('相对基准（百分点）', f'{gap*100:+.2f}' if gap is not None else '—'),
        ]
    )
    account_id = archive.cells[cell][2] + ':' + cell + ':base:' + str(phase)
    chart_scope = scope + '/' + key + '/' + str(phase)
    if not complete:
        st.warning('部分调仓起点缺少完整的累计收益，无法计算全部起点的中位数。')
    ledger_curve(store,chart_scope,dict(account=account_id,name=f'起点 {phase} · 成本后净值',
                                       rows=rows,index=index,benchmark=choice,issues=issues))
    details_scope = scope + '/' + key
    with disclosure(store, details_scope, "costs_open", "账户评价、参数与费用") as metrics:
        if metrics.open:
            st.caption("期初净值为 1。价格指数按首日开盘归一，取每日收盘，不计红利再投资。")
            _account_metrics(stats)
            horizon = catalog.models[mid]['prediction']['horizon'] if item else archive.plan.label['horizon']
            facts([('预测未来收益', f'{horizon} 个交易日'), ('账户持有', f'{contract.hold_market_days} 个交易日'),
                   ('选股间隔', f'{contract.rebalance_interval} 个交易日'), ('持仓上限', f'{contract.max_positions} 只'),
                   ('期初资金', f'{contract.initial_cash:,.0f} 元')])
            if item:
                st.caption('所属运行 · '+catalog.runs[entry['run']]['name'])
                p = item['spec']
                for r in [dict(date='基础费率',**p['fees']),*p['segments']]:
                    stamp = '按历史日期计税' if p.get('stamp_policy')=='dated_cn_v1' else f"卖出印花税万分之 {r['stamp']*10000:g}"
                    st.write(f"{r['date']} · 佣金万分之 {r['commission']*10000:g}，最低 {r['minimum']:g} 元 · {stamp} · 滑点 {r['slippage']*10000:g} 基点")
    with disclosure(store, details_scope, 'phases_open', f'查看全部 {len(phases)} 个调仓起点') as offsets:
        if offsets.open:
            _all_offsets(phases)
    if item:
        from ui.selection_attribution import show_attribution, show_study_comparison

        if 'ranking' in item['account']['outputs']:
            with disclosure(store, details_scope, "attribution", "选股与成交归因") as exposure:
                if exposure.open:
                    show_attribution(archive.reader, item['account'], phase, key)
        show_study_comparison(archive.reader, study, key, item['account']['end'])


def _account_metrics(stats):
    grid_table(
        [
            dict(
                annual=pct(stats['annualized_return']),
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
            ('annual', '扣费后年化收益'),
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


def _all_offsets(phases):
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
            ('phase', '调仓起点'),
            ('ret', '累计收益'),
            ('ann', '年化收益'),
            ('mdd', '最大回撤'),
            ('sharpe', '夏普'),
            ('hold', '平均持仓'),
            ('cost', '费用和滑点（元）'),
        ],
    )
