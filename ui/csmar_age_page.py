"""已发布的财报年龄及固定增量实验，只读取清单所指汇总。"""
import streamlit as st

from quant_core.csmar_age_read import summary


def age_page(settings):
    st.header('CSMAR 财报年龄对照')
    st.caption('250 自然日为主方案，200 自然日为固定对照。年龄从报告期末算至北京时间信号日。')
    tabs={'阶段覆盖':'coverage','历年四月':'april','数据年龄':'ages','模型 RankIC':'models',
          '同日配对差值':'comparisons','全部 21 相位账户':'accounts'}
    selected=tabs[st.selectbox('已发布的报告',list(tabs),key='csmar_age_table')]
    pool='all_frozen'
    if selected in ('coverage','april','ages'):
        pool=st.radio('统计分母',['all_frozen','price_volume_valid'],horizontal=True,key='csmar_age_pool',
                      format_func=lambda v:'原冻结证券日' if v=='all_frozen' else '原量价有效证券日')
    digest,frame=summary(settings,selected,pool=pool)
    name='all'
    if selected=='accounts':
        name=st.selectbox('模型',['A','B_250','C_250','B_200','C_200'],key='csmar_age_model')
        frame=frame.loc[frame.model.eq(name)]
        st.write(f'{name} 的 {len(frame)} 个相位成本后收益中位数为 {frame.total_return.median():.2%}，'
                 f'其中 {int(frame.total_return.lt(0).sum())} 个相位亏损。')
    meanings={'coverage':'份额以 0 至 1 表示，delta_pp 为百分点。四项指标须同时有效。',
              'april':'每年四月列出最低覆盖和恢复证券日，最长缺口按连续信号日计。',
              'ages':'单位为自然日。selected 为有可选报告的记录，recovered 为新补齐四项的证券日。',
              'models':'相关系数按信号日等权。21 和 42 个交易日区块分别估计区间。',
              'comparisons':'差值按同日同一预测候选计算。Top4 为报价收益，表中以小数表示。',
              'accounts':'历史模拟按原成本和成交约束逐相位核算，净收益、回撤均以小数表示。'}
    st.caption(meanings[selected])
    names={'period':'阶段或年份','month':'月份','model':'模型或差值','phase':'相位','stage':'评价阶段',
           'denominator':'原分母','valid200':'200日有效数','valid250':'250日有效数','recovered':'恢复证券日',
           'exits':'退出证券日','share200':'200日覆盖率','share250':'250日覆盖率','delta_pp':'增加百分点',
           'sessions':'交易日数','affected_sessions':'有恢复的交易日','longest_consecutive_gap':'最长连续恢复日数',
           'worst200':'200日最低覆盖','worst250':'250日最低覆盖','worst200_day':'200日最低日期','worst250_day':'250日最低日期',
           'kind':'统计对象','median':'年龄中位数','maximum':'年龄最大值','metric':'指标','value':'均值或差值',
           'valid_days':'有效评价日','observations_left':'左侧配对数','observations_right':'右侧配对数',
           'total_return':'成本后收益','max_drawdown':'最大回撤','costs':'总费用','mean_cash_weight':'平均现金权重',
           'last_locked_value':'期末锁定价值','realized':'已实现净损益','terminal':'期末未平仓净损益'}
    primary={'coverage':['period','denominator','valid200','valid250','recovered','delta_pp'],
             'april':['month','sessions','affected_sessions','recovered','worst200','worst250','longest_consecutive_gap'],
             'ages':['kind','median','p90','p99','maximum'],
             'models':['stage','model','value','valid_days','observations_left','lo42','hi42'],
             'comparisons':['stage','model','metric','value','valid_days','lo21','hi21','lo42','hi42'],
             'accounts':['phase','total_return','max_drawdown','costs','mean_cash_weight','realized','terminal','last_locked_value']}
    with st.container(key=f'csmar_age_view_{selected}_{pool}_{name}'):
        st.dataframe(frame,hide_index=True,width='stretch',column_order=primary[selected],column_config=names)
        st.caption('本地发布 SHA-256 · '+digest)
