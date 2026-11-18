"""Display the latest on-disk five-factor receipt and shadow-account registration."""
import pandas as pd
import streamlit as st

from quant_core.forward_finance_inputs import finance_root
from quant_core.forward_selection_campaign import status


def show_finance_inputs(reader, deployment):
    with st.expander('五因子前瞻输入与对照登记'):
        root = finance_root(reader.settings)
        labels={'same_day_market_cap_missing':'未收到信号日市值','same_day_cap_crosscheck_missing':'同日市值缺少独立复核',
                'no_verified_five_factor_cross_section':'BP 或归母 EP 无可评分截面','late':'超过开盘截止',
                'financial_receipts_incomplete':'财报或披露回执缺口',
                'incomplete_market_cap_batches':'部分市值批次尚缺','ordinary_book_evidence_missing':'普通股权益缺证',
                'parent_ttm_evidence_missing':'归母利润缺证','financial_ranking_unavailable':'财务截面缺少有效排名'}
        rows=[]
        report=status(reader.settings)
        for session in report['days']:
            day=session['signal']
            ref=session['review']
            if ref is None:
                if session['attempt']:
                    partial=reader.json(session['attempt'])
                    if reader.json(partial['momentum_snapshot'])['deployment']!=deployment:
                        raise ValueError('五因子原始批次与三动量登记不同版')
                    rows.append({'信号日':day,'决策日':session['decision'],'候选':partial['candidates'],
                                 '同日市值':None,'实际收到':partial['completed_at'],'时点核验':'采集待补',
                                 '原因':'、'.join(labels.get(k,k) for k in session['issues'])})
                elif session['state']=='missing':
                    rows.append({'信号日':day,'决策日':session['decision'],'候选':None,'同日市值':None,
                                 '时点核验':'已过截止','原因':'开盘前缺少整日回执'})
                continue
            check=reader.json(ref)
            capture=reader.json(check['input_receipt'])
            if (check['signal']!=day or check['decision']!=session['decision']
                    or reader.json(capture['momentum_snapshot'])['deployment']!=deployment):
                raise ValueError('五因子前瞻状态与原始批次不同版')
            rows.append({'信号日':day,'决策日':session['decision'],'候选':check['candidates'],
                         '同日市值':check['counts']['market_cap'],'普通股净资产':check['counts']['ordinary_book'],
                         '归母利润 TTM':check['counts']['parent_ttm'],'BP':check['counts']['bp'],'归母 EP':check['counts']['ep'],
                         '实际收到':check['received_at'],'时点核验':'通过' if check['ready'] else ('已过截止' if session['state']=='missing' else '待补证'),
                         '预测留档':'已提交' if session['event'] else '—',
                         '原因':'、'.join(labels.get(k,k) for k in check['issues'])})
        if rows:
            last=rows[-1]
            def count(field):
                return '待核' if last[field] is None else f'{last[field]:,} 只'
            st.write(f"最新信号 {last['信号日']} · 候选 {count('候选')} · 同日市值 {count('同日市值')} · {last['时点核验']}")
            st.dataframe(pd.DataFrame(rows),hide_index=True,width='stretch')
        else:
            st.caption('尚无已发布的五因子输入验收。')
        plan_file=root/'registration.json'
        if plan_file.exists():
            from quant_core.market_month import file_reference
            record=reader.json(file_reference(reader.settings,plan_file))
            st.write(f"三组模拟账户已登记 · 首个信号 {record['sessions'][0]['signal']} · {len(record['sessions'])} 个决策日")
        else:
            st.caption('三组模拟账户等待首个通过时点与来源核验的五因子输入批次。')
        ledger=report['shadow']
        if ledger['latest']:
            record=reader.json(ledger['latest'])
            st.write(f"最近模拟结算 {record['day']} · {ledger['days']} 个估值日 · 当日 {len(record['fills'])} 笔委托")
            st.caption(f"有 {len(ledger['missing_intents'])} 天缺盘前意向，{len(ledger['market_gaps'])} 天有证券缺市场报价。")
            st.dataframe(pd.DataFrame(ledger['pairs']).rename(columns={'left':'方法','right':'对照','days':'配对天数',
                         'mean_daily_bps':'日均成本后差（基点）','intervals':'21／42 日分块区间（收益率）'}),
                         hide_index=True,width='stretch')
            selected=st.selectbox('模拟账户与调仓起点',[a['account'] for a in ledger['accounts']],
                                  key='forward_selection_paper_account')
            account=record['accounts'][selected]
            st.write(f"权益 {account['equity']:,.2f} 元 · 现金 {account['cash']:,.2f} 元 · "
                     f"估值陈旧 {account['stale_value']:,.2f} 元 · 逾期未退出 {account['overdue_value']:,.2f} 元")
            trades=[o for o in record['fills'] if o['account']==selected]
            if trades:
                st.dataframe(pd.DataFrame(trades),hide_index=True,width='stretch')
            if account['lots']:
                st.dataframe(pd.DataFrame.from_dict(account['lots'],orient='index'),width='stretch')
        elif report['registration']:
            st.caption('模拟账户等待首个收盘估值与回执。')
