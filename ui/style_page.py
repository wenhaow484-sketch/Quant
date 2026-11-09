"""冻结财务特征的只读工作台入口。"""
from datetime import date

import pandas as pd
import streamlit as st

from quant_core.csmar_financial import read
from quant_core.style_review import StyleReview, catalogue


def style_page(settings):
    st.header('财务与规模风格')
    section=st.radio('查看内容',['特征目录','单股与组成项','覆盖与缺失','相关与报价','组合暴露','固定实验'],
                     horizontal=True,key='style_v1_section')
    if section=='特征目录':
        st.dataframe(catalogue(),hide_index=True,width='stretch')
        st.caption('7 个主位置，另列合并 ROA 对照。模型读取原值和缺失，标准化列用于解释。')
        return
    try:
        review=StyleReview(settings)
        st.caption('冻结区间 2021-01 至 2026-10 · 面板 '+review.pins['panel']['sha256'][:16]+' · 历史重建')
        if section=='单股与组成项':
            code=st.text_input('交易所代码','300750.SZ',key='style_symbol').strip().upper()
            day=st.date_input('信号日',value=date(2023,4,26),min_value=date(2021,1,1),max_value=date(2026,10,31))
            result=review.card(code,str(day))
            if result is None:
                st.info('这一天没有该证券的冻结候选。')
                return
            raw,values=result
            st.dataframe(values.rename(columns={'feature':'特征','raw':'原值','reason':'取值或缺失依据','style_z':'标准化暴露',
                'percentile':'同日分位','pool_n':'有效样本'}),hide_index=True,width='stretch')
            groups={'时间和报表':['report_period','report_age_days','first_disclosure','parent_public_day','price_day',
                              'financial_permitted_from','csmar_local_imported_at','historical_finance_receipt',
                              'share_verified_for','share_effective_day','share_public_day','shares_retrieved_at','kind','share_class'],
                    '金额（元）、股数（股）和报价':['plain_close','total_a_shares','total_shares','preferred_shares','m_a','m_q',
                              'book_common','profit_common','revenue_ytd','prior_revenue','assets','liabilities','parent_profit',
                              'parent_profit_ttm','parent_equity','previous_parent_equity','ocf_ytd','consolidated_profit_ytd']}
            for title,cols in groups.items():
                with st.expander(title):
                    st.dataframe(pd.DataFrame({'字段':cols,'值':[str(raw[k]) if pd.notna(raw[k]) else '—' for k in cols]}),hide_index=True)
            if 'sector_reported_revenue_reason' in raw:
                st.write('行业列报收入同比（独立查看口径）',raw.get('sector_reported_revenue_yoy') if pd.notna(raw.get('sector_reported_revenue_yoy')) else '—',raw['sector_reported_revenue_reason'])
            if st.button('核对该报告的组成项与来源行'):
                st.dataframe(review.components(code,str(day)),hide_index=True,width='stretch')
        elif section=='覆盖与缺失':
            axis=st.selectbox('分组',['all','year','month','stage','april','kind','share_class'])
            pool=st.radio('分母',['all','price_volume'],horizontal=True)
            st.dataframe(review.coverage(axis,pool),hide_index=True,width='stretch')
            month=st.selectbox('缺失原因月份',list(review.panel['months']),index=28)
            st.dataframe(review.reasons(month),hide_index=True,width='stretch')
        elif section=='相关与报价':
            key=st.selectbox('指标',['correlations','summary','tiers'])
            data=review.results('diagnostics',key)
            stage=st.selectbox('阶段',list(data.stage.unique()))
            part=data.loc[data.stage.eq(stage)]
            name='lhs' if key=='correlations' else 'indicator' if key=='summary' else 'factor_id'
            feature=st.selectbox('特征',list(part[name].unique()))
            st.dataframe(part.loc[part[name].eq(feature)],hide_index=True,width='stretch')
        elif section=='组合暴露':
            model=st.selectbox('已核对模型',['R0','R1'])
            phase=st.selectbox('相位',range(21))
            frame=review.holdings(model,phase)
            feature=st.selectbox('风格',list(frame.feature.unique()))
            frame=frame.loc[frame.feature.eq(feature)].set_index('date')
            st.line_chart(frame[['holding_conditional','candidate_mean']])
            st.dataframe(frame[['cash_weight','known_weight','unknown_weight','industry_unknown_weight',
                                'holding_conditional','candidate_mean','deviation_from_candidate_mean']],width='stretch')
            st.caption('行业身份未获历史准入，所有证券持仓的行业暴露未知。偏离以当日冻结候选为参照。')
        else:
            status=read(review.output('accounts','status'))
            st.dataframe(pd.DataFrame(list(status['groups'].items()),columns=['组','状态']),hide_index=True)
            mode=st.selectbox('实验明细',['全部相位','相位配对差','同日配对与区块区间','逐日配对','年度与四月'])
            if mode=='同日配对与区块区间':
                frame=review.paired_summary()
            else:
                key={'全部相位':'accounts','相位配对差':'account_differences','逐日配对':'paired_days','年度与四月':'account_intervals'}[mode]
                frame=review.results('accounts',key)
            st.dataframe(frame,hide_index=True,width='stretch')
    except (OSError,ValueError,KeyError) as exc:
        st.warning('该项冻结发布未就绪或输入未通过校验。'+(' 请检查证券代码或日期。' if isinstance(exc,ValueError) else ''))
