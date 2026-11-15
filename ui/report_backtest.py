"""Historical, cost-inclusive accounts. Index choice only affects the comparator."""

import streamlit as st

from ui.report_layout import component, grid_table, heading, pct, section, statistics
from ui.report_sources import Archive, BENCHMARKS, SOURCE_ERRORS, account, benchmark, source_issue
from quant_core.lab_store import LabStore
from ui.lab_results import LabArchive,publications,resolve

SOURCES = {'price_volume_v1': '静态量价', 'quarterly_v1': '静态与季度更新'}


def backtest_page(settings):
    heading('历史回测', '在成本后净值曲线上选一天，查看该账户的收盘持仓和成交。')
    with st.container(key='account_controls'):
        cols = st.columns([1.35, 1.2, 0.8, 1.1])
    store=LabStore(settings)
    sources=SOURCES|publications(store)
    source = cols[0].selectbox('实验', list(sources), format_func=sources.get, key='account_archive')
    item=resolve(store,source) if source.startswith('local/') else None
    archive = LabArchive(settings,item) if item else Archive(settings, source)
    cell = cols[1].selectbox('模型账户', list(archive.cells), key='account_model')
    phase = cols[2].selectbox('相位', list(archive.plan.phases), key='account_phase')
    choice = cols[3].selectbox('价格指数基准', list(BENCHMARKS), key='account_benchmark')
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
        st.caption(f"期初资金 {p['initial_cash']:,.2f} 元 · 最多 {p['positions']} 只 · 持有 {p['hold']} 日 · 间隔 {p['interval']} 日")
        with st.expander('查看本账户费用'):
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
    component('equity_curve')(
        key='account_curve',
        data=dict(
            account=account_id,
            name=cell + ' · 成本后净值',
            rows=rows,
            index=index,
            benchmark=choice,
            issues=issues,
        ),
    )
    st.caption('净值以期初资金为 1。价格指数以账户首日开盘为 1，按各交易日收盘估值，不含红利再投资。')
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
    with st.expander('查看全部 ' + str(len(phases)) + ' 个相位'):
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
