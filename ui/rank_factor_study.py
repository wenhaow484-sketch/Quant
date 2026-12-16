"""Inspect independently registered single-factor versions and their bound four-stock accounts."""
import json

import pandas as pd
from quant_core.infra.parquet import read_pinned_parquet
import streamlit as st

from quant_core.config import PROJECT_ROOT
from quant_core.infra.publication import PublicationReader
from ui.rank_exit_history import show_ledger
from ui.report_layout import heading
from ui.stock_notes import stock_frame


STUDY = 'single_factor_daily_top4'
TITLE = '单位成交额价格冲击与离近期低点距离 · 每日四股'
INDEX = PROJECT_ROOT/'research/factors/daily_top4_20261127.json'


def index():
    return json.loads(INDEX.read_bytes())


def read_version(reader, registry, factor):
    record = registry['versions'][factor]
    model = reader.json(record['model'])
    account = reader.json(record['account'])
    if (model['kind'] != 'rank_exit_scoring_v1' or account['kind'] != 'rank_exit_history_v1'
            or model['factor'] != factor or model['pool'] != 'main_chinext'
            or model['admission'] != registry['admission'] or account['spec']['admission'] != model['admission']
            or account['spec']['model'] != record['model'] or account['spec']['pool'] != model['pool']
            or account['spec']['factor'] != factor or account['end'] != model['closing_scores']['through']):
        raise ValueError('训练版本与账户绑定不匹配')
    return model, account


def report(settings):
    registry = index()
    reader = PublicationReader(settings)
    heading(TITLE, '主板＋创业板 · 单因子独立评分')
    versions = registry['versions']
    requested = st.session_state.pop('rank_factor_selected',None)
    if requested in versions:
        st.session_state['rank_factor_picker']=requested
    factor = st.radio('训练版本',list(versions),horizontal=True,key='rank_factor_picker',format_func=lambda f:versions[f]['name'])
    model, account = read_version(reader,registry,factor)
    from ui.factor_explanation import show_pinned_explanation
    show_pinned_explanation(reader,model['admission'],factor,model['expression'])
    panel = st.radio('查看', ['评分与预测','关联回测账户'],horizontal=True)
    if panel == '关联回测账户':
        show_ledger(reader,account,title=model['name']+' · 每日四股账户',score_label=model['name']+'分数')
        return
    show_evaluation(model)
    show_scores(reader,model)


def show_config(model):
    st.write('每日收盘在主板＋创业板候选内按分数降序排列，同分按稳定证券身份升序排列。')
    st.caption('因子检验期限 '+str(model['horizon'])+' 个交易日 · 评分截至 '+model['closing_scores']['through'])


def show_evaluation(model):
    rows = []
    for phase in ['筛选期','确认期','验证期','历史评价期']:
        a,b = model['periods'][phase]
        ev = model['evaluation'][phase]
        rows.append({'阶段':phase,'信号区间':f'{a} 至 {b}','IC':ev['ic'],'RankIC':ev['rank_ic'],'有效交易日':ev['days']})
    st.dataframe(pd.DataFrame(rows),hide_index=True,width='stretch')
    st.caption('20 日开盘收益只使用所在区间内已经成熟的报价标签。')


def show_scores(reader,model):
    factor = model['factor']
    extension = model['closing_scores']
    day = st.selectbox('收盘评分日期',list(reversed(extension['dates'])))
    scores = read_pinned_parquet(reader.file(extension['data']),columns=['trade_date','stock_code','security_id',factor])
    scores = scores.loc[scores.trade_date.eq(pd.Timestamp(day)) & scores[factor].notna()].sort_values(
        [factor,'security_id'],ascending=[False,True],ignore_index=True)
    scores['排名'] = scores.index+1
    st.caption(f'{day} 收盘 · {len(scores):,} 只可评分 · 下一个交易日开盘按账户规则尝试执行')
    if len(scores)>=4:
        cutoff = scores.loc[3,factor]
        tied = scores[factor].eq(cutoff).sum()
        if tied>1:
            st.caption(f'当日有 {tied} 只与第四名同分，同分证券按稳定身份升序排列。')
    code = st.text_input('查找当日证券代码')
    shown = scores.loc[scores.stock_code.str.contains(code.strip(),regex=False)] if code.strip() else scores.head(10)
    st.dataframe(stock_frame(shown[['排名','stock_code',factor]].rename(columns={'stock_code':'证券代码',factor:'分数'})),
                 hide_index=True,width='stretch')
