"""Published selection, execution and valuation evidence for the chosen accounts."""
import json
import pandas as pd
import streamlit as st
from ui.stock_notes import stock_frame
from quant_core.config import PROJECT_ROOT
from quant_core.lab_benchmark import planned_buy_mask

from quant_core.workbench.studies import deployment_status
from quant_core.workbench import accounts
from ui.components import value_label
from ui.security_attribution import show_securities
from ui.selection_style import show_style
from ui.forward_selection import show_finance_inputs


def show_attribution(reader,account,phase,key):
    outputs=account['outputs']
    if 'ranking' not in outputs:
        return
    benchmark=account.get('benchmark') or {}
    st.subheader('选股、成交和仓位归因')
    ranks=accounts.rankings(reader.file(outputs['ranking']))
    def phase_rows(ref):
        return accounts.phase_rows(reader.file(ref),phase)
    orders=phase_rows(outputs['orders'])
    buys=orders.loc[orders.side.eq('buy')]
    successful=buys.status.eq('simulated')
    planned=planned_buy_mask(buys)
    nav=phase_rows(outputs['nav']).sort_values('date')
    first,second,third,fourth=st.columns(4)
    def formatted(v):
        return f'{v:.2%}' if pd.notna(v) else '—'
    rank_ic=ranks.rank_ic.mean()
    first.metric('全池日均 RankIC',f'{rank_ic:.3f}' if pd.notna(rank_ic) else '—')
    second.metric(f"前 {account['contract']['max_positions']} 只日均报价收益",formatted(ranks.top_quote.mean()))
    third.metric('买入成交 / 计划买入',f'{successful.sum()} / {planned.sum()}')
    fourth.metric('账户净收益',formatted(nav.equity.iloc[-1]/account['contract']['initial_cash']-1))
    st.caption(f"有效排序日 {ranks.rank_ic.count()} / {len(ranks)} · 前列成熟报价 {ranks.top_observed.sum()} / {ranks.top_selected.sum()} · "
               f"调仓选中 {len(buys):,} 个名额 · 平均股票仓位 {(1-nav.cash/nav.equity).mean():.1%} · 费用及滑点 {nav.costs.sum():,.2f} 元")
    if 'attribution' in benchmark:
        rows=phase_rows(benchmark['attribution']).sort_values('date')
        last=rows.iloc[-1]
        st.caption(f"相对登记指数 {benchmark['code']} 的期末净值差分解（百分点） · 现金 {last.cash_contribution*100:+.2f} · "
                   f"持股及成交差异 {last.holding_contribution*100:+.2f} · 费用滑点 {last.cost_contribution*100:+.2f}")
        chart=rows.rename(columns={'date':'交易日','net_nav':'账户','matched_nav':'实际仓位匹配指数','index_nav':'全仓指数'})
        st.line_chart(chart,x='交易日',y=['账户','实际仓位匹配指数','全仓指数'])
        st.caption('匹配指数分别使用前收盘仓位和成交后开盘仓位，现金收益按零。持股差异含选股、实际成交与估值差异。')
    reasons=buys.loc[~successful,'status'].value_counts().rename_axis('状态代码').reset_index(name='次数')
    if len(reasons):
        reasons.insert(0,'买入未成交原因',reasons['状态代码'].map(lambda code:value_label('status',code)))
        st.dataframe(reasons,hide_index=True,width='stretch')
    fills=st.expander('逐日计划、成交与损益', key='fills-open-'+key, on_change='rerun')
    if fills.open:
        with fills:
            daily=nav.set_index('date')[['cash','equity','costs']].copy()
            for label,items in [('选中',buys),('计划买入',buys.loc[planned]),('实际成交',buys.loc[successful])]:
                daily[label]=items.groupby('date').size().reindex(daily.index,fill_value=0)
            daily['股票仓位']=1-daily.cash/daily.equity
            daily['日净收益']=daily.equity/daily.equity.shift(fill_value=account['contract']['initial_cash'])-1
            st.dataframe(daily.rename(columns={'cash':'现金','equity':'净资产','costs':'费用及滑点'}).rename_axis('估值日'),
                         width='stretch')
    denominator=st.expander('候选分母与期末未退出持仓', key='denominator-open-'+key, on_change='rerun')
    if denominator.open:
        with denominator:
            dates=ranks.signal_date.dt.strftime('%Y-%m-%d').tolist()
            day=st.selectbox('核对信号日',dates,index=len(dates)-1,key='selection-date-'+key)
            counts=accounts.candidates(reader.file(outputs['candidate_coverage']),day)
            st.dataframe(counts.rename(columns={'factor':'因子','entry_candidates':'当日可入池','entry_factor_valid':'入池中因子可用',
                    'scored_candidates':'最终评分','scored_factor_valid':'评分池中可用'}),hide_index=True,width='stretch')
            held=phase_rows(outputs['terminal_holdings'])
            if held.empty:
                st.caption('截止日空仓')
            else:
                st.dataframe(stock_frame(held[['stock_code','due_date','not_yet_due','suspended','stale','overdue','exit_status','value']].rename(columns={
                    'stock_code':'证券','due_date':'计划退出日','not_yet_due':'未到期','suspended':'停牌','stale':'沿用旧估值',
                    'overdue':'到期未退出','exit_status':'当日卖出状态','value':'估值（元）'})),hide_index=True,width='stretch')


def show_study_comparison(reader,study,key,end):
    release=json.loads((PROJECT_ROOT/'config/selection_release_v1.json').read_text(encoding='utf8'))
    if study!=release['study']:
        return
    with st.expander('同池基准与模型增量', key='study-comparison-'+key, on_change='rerun') as panel:
        if panel.open:
            _show_comparison(reader,release,key,end)


def _show_comparison(reader,release,key,end):
    study=release['study']
    windows=['historical','pilot']
    window=st.radio('对照窗口',windows,index=int(end<='2023-10-31'),horizontal=True,key='window-'+key,
        format_func=lambda v:'季度扩展 · 441 日' if v=='historical' else '固定窗口 · 60 日')
    report=reader.json(release[window])
    if report['study']!=study or report['window']!=window:
        raise ValueError('对照报告的研究组或日期与所选窗口不符')
    data=[]
    for name,r in report['results'].items():
        data.append({'方法':name,'全池 RankIC':f"{r['rank_ic']:.4f}",'成本后累计收益':f"{r['net_median']:.2%}",
                     '平均股票仓位':f"{r['mean_stock_weight_median']:.1%}",'费用及滑点（元）':round(r['fees_slippage_median'],2)})
    st.dataframe(data,hide_index=True,width='stretch')
    st.caption('累计收益、平均仓位与费用取 21 个调仓起点的中位数。排序评价只使用截止日已成熟的报价。')
    stats=[]
    for pair in report['paired']:
        row={'同日配对':pair['left']+' − '+pair['right'],'日均差（基点）':round(pair['mean_daily_net_difference']*10000,2)}
        for size,(lo,hi) in pair['intervals'].items():
            row[f'{size} 日分块 95% 区间（基点）']=f'{lo*10000:+.2f} 至 {hi*10000:+.2f}'
        stats.append(row)
    st.dataframe(stats,hide_index=True,width='stretch')
    st.caption('每个交易日先对相同起点配对，再对时间序列分块抽样。1 个基点等于 0.01 个百分点。')
    exposure_panel=st.expander('分季度差异与持仓暴露', key='quarters-open-'+key, on_change='rerun')
    if exposure_panel.open:
        with exposure_panel:
            quarters={p['left']+' − '+p['right']:p['quarters'] for p in report['paired']}
            st.dataframe((pd.DataFrame(quarters)*10000).round(2).rename_axis('季度 · 日均基点'),width='stretch')
            if window=='historical':
                exposure=reader.json(release['exposure'])
                if exposure['historical']!=release['historical']:
                    raise ValueError('持仓暴露与历史报告版本不符')
                day=st.selectbox('暴露估值日',exposure['checkpoints'],index=len(exposure['checkpoints'])-1,key='exposure-'+key)
                table=[]
                for name,phases in exposure['exposures'][day].items():
                    frame=pd.DataFrame(phases)
                    v=frame.drop(columns='sector_stock_weights').median()
                    sectors=pd.DataFrame(frame.sector_stock_weights.tolist()).fillna(0).mean().nlargest(3)
                    table.append({'方法':name,'持仓市值中位数（亿元）':round(v.median_cap_cny/1e8,2),
                        '前五只占股票仓位':f'{v.top5_stock_weight:.1%}','持股 HHI':round(v.stock_hhi,4),
                        '市值未知':f'{v.cap_unknown:.1%}','行业未知':f'{v.industry_unknown:.1%}',
                        '平均权重前三行业':'、'.join(f'{k} {n:.1%}' for k,n in sectors.items())})
                st.dataframe(table,hide_index=True,width='stretch')
                market=exposure['candidate_cap'][day]
                st.caption(f"当日冻结候选 {market['candidates']:,} 只，已知市值 {market['known_caps']:,} 只，"
                           f"中位数 {market['median_cap_cny']/1e8:.2f} 亿元。行业和市值用于事后归因；历史可得日待核。")
    if window=='historical':
        try:
            show_securities(reader, release['historical'], key)
        except (OSError,ValueError) as error:
            st.warning(f'逐股归因发布文件无法核验（{type(error).__name__}），请检查本地发布版本。')
        try:
            show_style(reader, release['historical'], key)
        except (OSError,ValueError,KeyError) as error:
            st.warning(f'风格归因发布文件无法核验（{type(error).__name__}），请检查本地发布版本。')
    try:
        show_finance_inputs(reader, release['deployment'])
    except (OSError,ValueError) as error:
        st.warning(f'五因子前瞻回执无法核验（{type(error).__name__}），请检查本地发布版本。')
    with st.expander('三动量前瞻留档进度', key='deployment-'+key, on_change='rerun') as panel:
        if not panel.open:
            return
        plan=reader.json(release['deployment'])
        status=deployment_status(reader,release)
        if status is None:
            st.info('已登记 20 个决策日，等待首次状态发布。')
            return
        counts=status['counts']
        st.write(f"已登记 {status['expected']} 日 · 准时 {counts['on_time']} · 迟到 {counts['late']} · "
                 f"缺失 {counts['missing']} · 接收窗口内 {counts['due']} · 待开始 {counts['pending']}")
        labels=dict(on_time='准时',late='迟到',missing='缺失',due='接收窗口内',pending='待开始')
        days=pd.DataFrame(status['sessions']).drop(columns='event')
        days['status']=days.status.map(labels)
        st.dataframe(days.rename(columns=dict(signal='信号日',decision='决策日',status='状态',attempts='已结束的接收尝试',
                evaluated='已评价',received_at='实际收到',generated_at='实际评分',candidates='评分数',last_issue='最近缺因')),
                hide_index=True,width='stretch')
        stamp=pd.Timestamp(status['as_of']).tz_convert('Asia/Shanghai')
        st.caption(f"状态发布于 {stamp:%Y-%m-%d %H:%M} · 模型 {plan['model_version']} · 成熟后追加报价评价")
