"""Research-method controls and views for already published diagnostics."""

from datetime import datetime, timezone

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from quant_core.cross_section import FEATURE_METHODS, TARGET_METHODS
from quant_core.lab_tasks import read_log, request_cancel
from quant_core.lab_store import LabStore
from quant_core.infra.publication import PublicationReader
from quant_core.workbench.reports import parquet
from quant_core.workbench.accounts import phase_rows
from ui.view_state import select


FEATURE_LABELS = {'raw':'原始值', 'mad_rank':'MAD 缩尾后截面分位', 'mad_zscore':'MAD 缩尾后截面 z-score'}
TARGET_LABELS = {'raw':'原始收益', 'demean':'当日收益去均值', 'rank':'当日收益截面排名'}
STAMP_LABELS = {'dated_cn_v1':'按历史日期自动计算', 'custom':'自定义固定或分段费率'}
BENCHMARK_LABELS = {'000852.SH':'中证1000', '000905.SH':'中证500', '000300.SH':'沪深300', 'none':'不计算基准超额'}


def method_controls(parameters, editor_input):
    st.subheader('研究方法')
    left, right = st.columns(2)
    parameters['feature_transform'] = left.selectbox('因子截面处理', FEATURE_METHODS,
        index=FEATURE_METHODS.index(parameters['feature_transform']), format_func=FEATURE_LABELS.get,
        **editor_input('le_feature_transform'))
    parameters['target_transform'] = right.selectbox('训练标签', TARGET_METHODS,
        index=TARGET_METHODS.index(parameters['target_transform']), format_func=TARGET_LABELS.get,
        **editor_input('le_target_transform'))
    parameters['mad_scale'] = left.number_input('MAD 倍数', 1., 10., float(parameters['mad_scale']),
                                               **editor_input('le_mad_scale'))
    parameters['missing_flags'] = right.checkbox('添加各因子的缺失标志', parameters['missing_flags'],
                                                  **editor_input('le_missing_flags'))
    st.caption('截面处理仅使用信号日候选。缺失值保留；训练标签先按截止时点剔除未成熟收益，再处理。评价仍使用原始报价收益。')
    with st.expander('单因子诊断设置'):
        text = st.text_input('诊断期限（交易日，逗号分隔）', ','.join(map(str, parameters['diagnostic_horizons'])),
                             **editor_input('le_diagnostic_horizons'))
        parameters['diagnostic_horizons'] = [int(value.strip()) for value in text.replace('，', ',').split(',') if value.strip()]
        parameters['diagnostic_groups'] = st.selectbox('因子分组数', [5, 10],
            index=int(parameters['diagnostic_groups'] == 10), **editor_input('le_diagnostic_groups'))
        st.caption('显式点击「运行因子诊断」才计算。诊断覆盖验证段和历史评价段，不训练模型。')


def task_details(store, row):
    active = row['state'] in ('queued', 'running', 'cancelling')
    if active:
        elapsed = datetime.now(timezone.utc) - datetime.fromisoformat(row['created'])
        st.caption(f'提交后已过 {int(elapsed.total_seconds())} 秒（含排队）')
    if row['state'] in ('queued', 'running') and st.button('取消任务', key='cancel_' + row['id']):
        request_cancel(store, row['id'])
        st.rerun()
    if row['state'] == 'cancelling':
        st.info('已请求取消，当前训练或文件核验结束后停止。')
    with st.expander('任务日志', expanded=row['state'] == 'failed'):
        st.code(read_log(store, row['id']) or '此运行尚无日志；旧版任务没有补写日志。', language=None)


def diagnostic_view(settings, result, key):
    store = LabStore(settings)
    scope = 'diagnostics/' + key
    reader = PublicationReader(settings)
    tables = {name: parquet(reader.file(reference)) for name, reference in result['outputs'].items()}
    daily = tables['daily']
    left, right = st.columns(2)
    stage = select(store, scope, 'stage', '诊断阶段', ['validation', 'diagnostic'], host=left,
                   labeler=lambda value: '验证段' if value == 'validation' else '历史评价段')
    factor = select(store, scope, 'factor', '诊断因子', result['factors'], host=right)
    view = daily.loc[daily.stage.eq(stage) & daily.factor_id.eq(factor)]
    if view.empty:
        st.info('这个阶段没有候选。')
        return
    st.caption(FEATURE_LABELS[result['feature_transform']] + ' · 第 1 组为因子最高组 · 每日最少 20 对才计算 IC')
    decay = view.groupby('horizon', as_index=False).agg(IC=('ic', 'mean'), RankIC=('rank_ic', 'mean'),
        有效日=('rank_ic', 'count'), 候选=('candidates', 'sum'), 缺失=('factor_missing', 'sum'), 配对=('pairs', 'sum'))
    st.dataframe(decay.rename(columns={'horizon':'预测交易日'}), hide_index=True, width='stretch')
    st.line_chart(decay, x='horizon', y=['IC', 'RankIC'], x_label='预测交易日', y_label='日均相关系数')
    horizon = select(store, scope, 'horizon', '查看诊断期限', result['horizons'])
    selected = view.loc[view.horizon.eq(horizon)]
    st.line_chart(selected, x='trade_date', y=['ic', 'rank_ic'], y_label='逐日 IC / RankIC')
    groups = tables['groups']
    groups = groups.loc[groups.stage.eq(stage) & groups.factor_id.eq(factor) & groups.horizon.eq(horizon)]
    grouped = groups.groupby('quantile', as_index=False).agg(
        平均报价收益=('quote_return', 'mean'), 对候选等权报价差=('excess_quote_return','mean'),
        目标权重换手=('target_turnover','mean'), 入选=('selected','sum'), 可观察=('observed','sum'))
    st.dataframe(grouped.rename(columns={'quantile':'分组'}), hide_index=True, width='stretch')
    st.caption('报价均值仅来自已成熟且可观察的标签，表中保留缺失数量；候选等权报价参照和高低组差都不是可交易基准或多空业绩。目标权重换手忽略收益漂移和无法成交。')
    with st.expander('分组报价路径（无成本，按期限分相位）'):
        paths = tables['quote_paths']
        paths = paths.loc[paths.stage.eq(stage) & paths.factor_id.eq(factor) & paths.horizon.eq(horizon)]
        if not paths.empty:
            phase = select(store, scope + '/' + str(horizon), 'phase', '报价路径起点', [int(value) for value in sorted(paths.phase.unique())])
            chosen = paths.loc[paths.phase.eq(phase)]
            if 'realization_date' not in chosen:
                st.caption('旧发布按信号日保存，表中为该信号随后一个持有期的报价结果。')
                st.dataframe(chosen[['trade_date','quantile','quote_nav']], hide_index=True)
            else:
                curve = chosen.dropna(subset=['realization_date']).pivot(index='realization_date', columns='quantile', values='quote_nav')
                curve = curve.dropna(how='all')
                if curve.notna().any().any():
                    st.line_chart(curve, x_label='收益实现日')
                else:
                    st.info('此起点缺少已实现且完整的组内报价。')
        st.caption('每条路径间隔 H 个交易日，避免把重叠的 H 日收益连续复利；任一期有缺口，其后路径保留为空。实际成交、成本和退市处置见独立回测账户。')
    with st.expander('分年稳定性与因子相关'):
        yearly = tables['yearly']
        st.dataframe(yearly.loc[yearly.stage.eq(stage) & yearly.factor_id.eq(factor)], hide_index=True, width='stretch')
        correlations = tables['correlations']
        correlations = correlations.loc[correlations.stage.eq(stage) & correlations.horizon.eq(horizon)]
        if not correlations.empty:
            matrix = pd.DataFrame(index=result['factors'], columns=result['factors'], dtype=float)
            for row in correlations.groupby(['left', 'right'], as_index=False).spearman.mean().itertuples():
                matrix.loc[row.left, row.right] = matrix.loc[row.right, row.left] = row.spearman
            st.plotly_chart(go.Figure(go.Heatmap(z=matrix.to_numpy(), x=matrix.columns, y=matrix.index,
                                                zmin=-1, zmax=1, colorscale='RdBu')), width='stretch')
            st.caption('同一天候选中的两因子共同有效样本；对角线未重复计算，保持为空。')


def benchmark_view(reader, account, key, store):
    benchmark = account.get('benchmark')
    if not benchmark:
        return
    with st.expander('基准超额、跟踪误差与分年表现'):
        st.caption(BENCHMARK_LABELS[benchmark['code']] + '价格指数 · 首日开盘至末日收盘 · 指数不含分红再投资或交易成本')
        metrics = parquet(reader.file(benchmark['metrics']))
        phase = select(store, 'benchmark/' + key, 'phase', '超额评价起点', [int(value) for value in sorted(metrics.phase.unique())])
        table = metrics.loc[metrics.phase.eq(phase)].copy()
        table['return_difference'] *= 100
        for column in ('strategy_return','benchmark_return','relative_return','tracking_error'):
            table[column] = table[column].map(lambda value: f'{value:.2%}' if pd.notna(value) else '—')
        st.dataframe(table.rename(columns={
            'period':'期间', 'days':'交易日', 'strategy_return':'账户收益', 'benchmark_return':'指数收益',
            'return_difference':'收益差（百分点）', 'relative_return':'相对净值收益',
            'tracking_error':'年化跟踪误差', 'information_ratio':'信息比率'}), hide_index=True, width='stretch')
        curve = phase_rows(reader.file(benchmark['nav']),phase,ordered=True)
        curve = curve.rename(columns={'date':'交易日','strategy_nav':'账户净值','benchmark_nav':'指数净值','relative_nav':'相对净值'})
        st.line_chart(curve, x='交易日', y=['账户净值','指数净值','相对净值'])
