"""Single-factor price diagnostics and preregistered multi-factor archives."""

import math
import streamlit as st

from quant_core.workbench_factors import active_factors
from ui.report_layout import count, grid_table, heading, pct, section, statistics
from ui.report_sources import Archive, current_finance_version, price_diagnostics, style_diagnostic, source_issue, SOURCE_ERRORS, release_factors

STAGE = {'validation': '验证段', 'diagnostic': '历史诊断段', 'all_evaluated': '整个已评价区间'}
STUDIES = {'price_volume_v1': '静态量价 · M0–M3', 'quarterly_v1': '静态与季度更新 · M0 / M1'}
QUANTILES = [('q1', 'Q1 高值'), ('q2', 'Q2'), ('q3', 'Q3'), ('q4', 'Q4'), ('q5', 'Q5 低值')]


def dec(value):
    return f'{value:.4f}' if value is not None and math.isfinite(value) else '—'


def tiers(groups):
    values = [dict(tier='20 日平均报价收益', **{'q' + str(i): pct(groups.get(i)) for i in range(1, 6)})]
    grid_table(values, [('tier', '分组'), *QUANTILES])


def single(settings, f):
    if f.source == 'finance':
        st.info(f'{f.name} · {f.version} 尚无已发布的单因子评价。')
        if f.key not in ('bp', 'size'):
            return
        frame, groups, digest = style_diagnostic(settings, f.key)
        section('V2 历史诊断', 'Size 与 BP 的共同样本 · ' + digest[:12])
        rows = [
            dict(
                stage=STAGE.get(r.stage, r.stage),
                ic=dec(r.ic),
                rank=dec(r.rank_ic),
                pairs=count(r.pairs),
                days=f'{r.valid_days} / {r.days}',
            )
            for r in frame.itertuples()
        ]
        grid_table(
            rows,
            [
                ('stage', '阶段'),
                ('ic', 'IC'),
                ('rank', 'RankIC'),
                ('pairs', '有效配对'),
                ('days', '有效日 / 信号日'),
            ],
        )
        selected = st.selectbox(
            '查看分组的历史阶段',
            list(groups.stage.unique()),
            format_func=lambda k: STAGE.get(k, k),
            key='v2_group_stage',
        )
        tiers(groups.loc[groups.stage.eq(selected)].set_index('quantile').quote_return)
        return
    results = price_diagnostics(settings, f)
    if not results:
        st.info(f'{f.name} 的当前版本尚无已发布评价。')
        return
    idx = 0
    if len(results) > 1:
        idx = st.selectbox(
            '评价档案',
            range(len(results)),
            format_func=lambda j: results[j]['start']
            + ' — '
            + results[j]['end']
            + ' · '
            + results[j]['source'][:8],
        )
    rec = results[idx]
    st.caption(
        f"{f.version} · {STAGE.get(rec['stage'],rec['stage'])}　{rec['start']} — {rec['end']} · {rec['source'][:12]}"
    )
    v = rec['stats']
    statistics(
        [
            ('平均 RankIC', dec(v['mean_rank_ic'])),
            ('有效配对', count(v['pairs'])),
            ('有效日 / 信号日', f"{v['valid_days']} / {v['days']}"),
        ]
    )
    tiers(rec['groups'])
    grid_table(
        [
            dict(year=r.year, rank=dec(r.rank_ic_mean), pairs=count(r.pairs), days=r.valid_days)
            for r in rec['years'].itertuples()
        ],
        [('year', '年度'), ('rank', '平均 RankIC'), ('pairs', '有效配对'), ('days', '有效天数')],
    )


def model_page(settings):
    heading('模型研究', '查看已发布的单因子评价和同阶段多因子实验。')
    from ui.lab_results import model_view
    model_view(settings)
    with st.container(key='single_factor_section'):
        single_section(settings)
    with st.container(key='multi_factor_section'):
        multi_section(settings)


def single_section(settings):
    section('单因子研究', '20 个市场日远期报价')
    items = {f.key: f for f in release_factors(current_finance_version())}
    key = st.selectbox(
        '研究因子',
        list(items),
        index=list(items).index('mom_20'),
        format_func=lambda k: items[k].name,
        key='single_factor',
    )
    try:
        single(settings, items[key])
    except SOURCE_ERRORS as exc:
        st.warning('单因子档案待核 · ' + source_issue(exc))


def multi_section(settings):
    section('多因子研究', 'XGBoost 非线性模型')
    left, right = st.columns([2, 1])
    source = left.selectbox('实验档案', list(STUDIES), format_func=STUDIES.get, key='model_archive')
    stages = ['diagnostic', 'validation'] if source == 'price_volume_v1' else ['diagnostic']
    stage = right.selectbox('评价阶段', stages, format_func=STAGE.get, key='model_stage')
    try:
        archive = Archive(settings, source)
        df = archive.model_results(stage)
        if df.empty:
            st.info('该阶段尚无已发布的评价。')
        else:
            st.caption(
                f"{df.iloc[0].start} — {df.iloc[0].end} · 同一批证券日 · 发布 {archive.ref['sha256'][:12]}"
            )
            names = {f.key: f.name for f in active_factors()}
            rows = [
                dict(
                    model=r.model,
                    features='、'.join(names.get(key,key) for key in r.features.split(' / ')),
                    ic=dec(r.ic),
                    rank=dec(r.rank_ic),
                    days=f'{r.valid} / {r.days}',
                    pairs=count(r.pairs),
                    **{f'q{i}': pct(getattr(r, f'q{i}')) for i in range(1, 6)},
                )
                for r in df.itertuples()
            ]
            grid_table(
                rows,
                [
                    ('model', '模型'),
                    ('features', '输入特征'),
                    ('ic', 'IC'),
                    ('rank', 'RankIC'),
                    ('days', '有效日 / 总日数'),
                    ('pairs', '已观测标签'),
                ],
            )
            grid_table(rows, [('model', '20 日平均报价收益'), *QUANTILES])
    except SOURCE_ERRORS as exc:
        st.warning('多因子档案待核 · ' + source_issue(exc))
    st.caption('此处是冻结量价档案。自行训练的算法在「我的模型」查看。')
