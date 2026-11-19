"""Monthly quality matrix, daily drill and catalog from one registry."""

import streamlit as st
from quant_core.lab_store import LabStore
from quant_core.published_experiments import PublicationReader
from ui.view_state import saved, select, user_change

from quant_core.workbench_factors import finance_label
from ui.report_layout import component, count, esc, grid_table, heading, pct, section, statistics
from ui.early_history import show_early_history
from ui.early_financial_inputs import show_early_financial_inputs
from ui.report_sources import QualityIndex, REASONS, SOURCE_ERRORS, current_finance_version, source_issue


def why_list(why):
    return '；'.join(
        f'{REASONS.get(k, k)} {v:,}' for k, v in sorted(why.items(), key=lambda item: -item[1])
    )


def quality_page(settings):
    view = select(LabStore(settings), "quality", "domain", "质量视图", ["历史行情因子", "财务与估值"])
    if view == "历史行情因子":
        from ui.market_factors import market_quality
        market_quality(settings)
        try:
            show_early_history(PublicationReader(settings), "quality")
        except SOURCE_ERRORS as exc:
            st.warning("早期行情来源待核 · " + source_issue(exc))
        return
    finance_quality(settings)


def finance_quality(settings):
    version=current_finance_version()
    index = QualityIndex(settings, version=version)
    total, joint = index.overview()
    heading('数据质量', '按交易月份查看每个因子的有效数与缺失原因。', f'财务 {finance_label(version)} · 2021.01 — 2026.10')
    statistics(
        [
            ('八项财务与估值共同覆盖', pct(joint / total if total else None)),
            ('八项均有效的证券日', count(joint)),
            ('量价合格证券日', count(total)),
        ]
    )
    if joint is not None and index.changes:
        change = index.changes['all_eight']
        st.caption(f"本轮八项共同新增 {change['added']:,} 个证券日，退出 {change['exited']:,} 个。"
                   f"仍有 {index.endpoint_gaps['eligible_days']:,} 个证券日只缺计算 ROE、ROA 的期末归母权益和总资产。")
    section('因子覆盖时间轴', f'{len(index.items)} 个因子 · {len(index.months)} 个月')
    if index.issues:
        st.warning('部分月份来源待核。将鼠标移到纹理格可查看原因。')
    store = LabStore(settings)
    scope = 'quality/' + version
    selected = saved(store, scope).get('cell')
    data = index.timeline()
    data['selected'] = selected

    def choose():
        value = st.session_state['coverage_matrix'].cell
        if (
            isinstance(value, dict)
            and value.get('factor') in {f.key for f in index.items}
            and value.get('month') in index.months
        ):
            user_change(store, scope, cell={'factor':value['factor'],'month':value['month']})

    component('timeline')(data=data, key='coverage_matrix', on_cell_change=choose)
    reader = PublicationReader(settings)
    try:
        show_early_financial_inputs(reader, 'quality')
    except SOURCE_ERRORS as exc:
        st.warning('早期财务来源待核 · ' + source_issue(exc))
    if not selected:
        return
    key, month = selected['factor'], selected['month']
    factor = next((f for f in index.items if f.key == key), None)
    if not factor or month not in index.months:
        return
    section(f'{factor.name} · {month}', '逐交易日覆盖')
    metric = index.cell(month, key)
    if metric is None:
        st.warning('来源待核 · ' + index.issues.get(month, '该因子尚无对应版本的质量统计'))
        return
    total = index.parts[month]['statistics']['total']
    st.markdown(
        f"有效 **{metric['ok']:,} / {total:,}**　缺失 **{total-metric['ok']:,}**　"
        + (why_list(metric['why']) or ('无合格样本' if total == 0 else '全部有效'))
    )
    try:
        days = index.days(month, key)
    except SOURCE_ERRORS as exc:
        st.warning('逐日统计待核 · ' + source_issue(exc))
        return
    grid_table(
        [
            dict(
                date=r['day'],
                ok=count(r['ok']),
                total=count(r['total']),
                missing=count(r['total'] - r['ok']),
                ratio=pct(r['ok'] / r['total']) if r['total'] else '无合格样本',
                why=why_list(r['why']) or '—',
            )
            for r in days
        ],
        [
            ('date', '交易日'),
            ('ratio', '覆盖率'),
            ('ok', '有效'),
            ('total', '量价合格'),
            ('missing', '缺失'),
            ('why', '缺失原因及证券日数'),
        ],
    )
    st.caption('只读汇总 ' + index.digest[:12] + ' · 统计单位为证券日。')


def factor_cards(factors, rows, changes=None, opened=None):
    by_key = {r['key']: r for r in rows}
    groups = {}
    for f in factors:
        row = by_key[f.key]
        coverage = (
            pct(row['valid'] / row['total']) if row['valid'] is not None and row['total'] else '来源待核'
        )
        clock = (
            '已完成的信号日行情，历史信号按北京时间 15:01。'
            if f.source != 'finance' or f.key == 'size'
            else '实际披露次日起可用，信号日查当时版本，主报告从期末起最多 250 天。'
        )
        change = (changes or {}).get(f.key)
        change_detail = ''
        if change and row['valid'] is not None:
            change_detail = (f"<dt>本轮补缺</dt><dd>新增 {count(change['added'])}，退出 {count(change['exited'])} 个证券日</dd>")
        content = f"""<article class="factor-card" data-factor="{esc(f.key)}"><div class="factor-top"><h3>{esc(f.name)}</h3>
        <b title="量价合格池全期间覆盖率">{esc(coverage)}</b></div><p class="factor-formula">{esc(f.formula)}</p>
        <div class="factor-meta">{esc(f.unit)} · {esc(f.version)}</div><details{' open' if (opened or {}).get(f.key) else ''}><summary>组成与使用条件</summary>
        <dl><dt>组成项</dt><dd>{esc(f.fields)}</dd><dt>可用时点</dt><dd>{esc(clock)}</dd>
        <dt>使用限制</dt><dd>{esc(f.boundary)}</dd><dt>有效数</dt><dd>{count(row['valid'])} / {count(row['total'])} 个证券日</dd>{change_detail}</dl></details></article>"""
        groups.setdefault(f.group, []).append(content)
    return groups


def library_page(settings):
    view = select(LabStore(settings), "library", "domain", "因子库视图", ["行情因子与公式", "财务与冻结因子目录"])
    if view == "行情因子与公式":
        from ui.market_formula_library import market_library
        market_library(settings)
        return
    finance_library(settings)


def finance_library(settings):
    version = current_finance_version()
    index = QualityIndex(settings, version=version)
    store = LabStore(settings)
    scope = 'library/' + version
    opened = saved(store, scope)
    heading(
        '因子库', '查看计算公式、全期覆盖率，以及每项因子的使用条件。', f'{len(index.items)} 个活跃因子'
    )
    for label, cards in factor_cards(index.items, index.rows(), index.changes, opened).items():
        section(label)
        st.html('<div class="factor-cards">' + ''.join(cards) + '</div>')
    def toggle():
        change = st.session_state.factor_disclosures.change
        if isinstance(change,dict) and change.get('factor') in {f.key for f in index.items} and type(change.get('open')) is bool:
            user_change(store, scope, **{change['factor']:change['open']})
    component('factor_disclosures')(key='factor_disclosures', data=dict(opened=opened), on_change_change=toggle)
