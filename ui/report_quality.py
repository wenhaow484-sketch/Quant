"""Monthly quality matrix, daily drill and catalog from one registry."""

import streamlit as st
from quant_core.lab_store import LabStore
from quant_core.published_experiments import PublicationReader
from ui.view_state import saved, select, user_change, widget_key

from quant_core.workbench_factors import finance_label
from ui.report_layout import component, count, esc, grid_table, heading, pct, section
from ui.early_history import show_early_history
from ui.early_financial_inputs import show_early_financial_inputs
from ui.report_sources import QualityIndex, REASONS, SOURCE_ERRORS, current_finance_version, source_issue


def why_list(why):
    return '；'.join(
        f'{REASONS.get(k, k)} {v:,}' for k, v in sorted(why.items(), key=lambda item: -item[1])
    )


def quality_page(settings):
    heading('数据与运维', '历史行情、收盘、财务、分钟与龙虎榜覆盖核验及仓库健康巡检。')
    views = ["历史行情因子", "最新收盘数据", "财务与估值", "分钟行情", "龙虎榜", "仓库健康巡检"]
    store = LabStore(settings)
    with st.container(key='quality_views'):
        linked_view = st.query_params.get('view')
        linked_labels = {'closing': '最新收盘数据', 'minute': '分钟行情', 'lhb': '龙虎榜', 'health': '仓库健康巡检'}
        if linked_view in linked_labels:
            # Save preferences only when the user changes views after opening a direct link.
            link_key = f'{linked_view}_link_view'
            def choose_from_link():
                selected = st.session_state[link_key]
                st.query_params.pop('view', None)
                st.session_state[widget_key('quality', 'domain')] = selected
                user_change(store, 'quality', domain=selected)
            view = st.radio("质量视图", views, index=views.index(linked_labels[linked_view]), horizontal=True,
                            label_visibility="collapsed", key=link_key, on_change=choose_from_link)
        else:
            view = select(store, "quality", "domain", "质量视图", views, kind="radio", label_visibility="collapsed")
    if view == "仓库健康巡检":
        from ui.warehouse_health import warehouse_health_view
        warehouse_health_view(settings)
        return
    if view == "龙虎榜":
        from ui.lhb_quality import lhb_quality
        lhb_quality(settings)
        return
    if view == "分钟行情":
        from ui.minute_quality import minute_quality
        minute_quality(settings)
        return
    if view == "最新收盘数据":
        from ui.closing_quality import closing_quality
        closing_quality(settings)
        return
    if view == "历史行情因子":
        from ui.market_factors import market_quality
        market_quality(settings)
        try:
            show_early_history(PublicationReader(settings), "quality")
        except SOURCE_ERRORS as exc:
            st.warning("早期行情来源待核 · " + source_issue(exc))
        return
    finance_quality(settings)
    try:
        show_early_financial_inputs(PublicationReader(settings), 'quality')
    except SOURCE_ERRORS as exc:
        st.warning('早期财务来源待核 · ' + source_issue(exc))


def finance_quality(settings):
    version=current_finance_version()
    index = QualityIndex(settings, version=version)
    total, joint = index.overview()
    from ui.market_factors import visible_months
    section('财务与估值覆盖', f'财务 {finance_label(version)} · {index.months[0]} 至 {index.months[-1]}')
    st.markdown(f"**八项财务与估值共同覆盖**　{pct(joint / total if total else None)}"
                f"　·　已核验月份 {len(index.parts)} / {len(index.months)}　·　来源待核 {len(index.issues)} 个月")
    if index.issues:
        st.warning('来源待核 · ' + '、'.join(dict.fromkeys(index.issues.values())))
    elif missing := [f.name for f in index.items if f.key not in index.compatible]:
        st.warning('尚无匹配本版的覆盖统计 · ' + '、'.join(missing))
    with st.expander('版本与口径'):
        st.write(f'八项均有效 {count(joint)} 个证券日 / 量价合格 {count(total)} 个证券日。')
        if index.digest:
            st.caption('质量汇总 SHA-256 · ' + index.digest)
        if index.residual_ref:
            st.caption('缺失证券台账 SHA-256 · ' + index.residual_ref['sha256'])
        if index.book_ref:
            st.caption('BP 缺失原因审查版本 SHA-256 · ' + index.book_ref['sha256'])
        st.caption(f'共 {len(index.items)} 个因子，{len(index.months)} 个月。')
        if joint is not None and index.changes:
            change = index.changes['all_eight']
            st.caption(f"本轮八项共同新增 {change['added']:,} 个证券日，退出 {change['exited']:,} 个。"
                       f"仍有 {index.endpoint_gaps['eligible_days']:,} 个证券日只缺计算 ROE、ROA 的期末归母权益和总资产。")
    store = LabStore(settings)
    scope = 'quality/' + version
    selected = saved(store, scope).get('cell')
    months = visible_months(store, scope, index.months)
    if selected and selected.get('month') and selected['month'] not in months:
        selected = None
    data = index.timeline(months)
    data['selected'] = selected

    def choose():
        value = st.session_state['coverage_matrix'].cell
        if (
            isinstance(value, dict)
            and value.get('factor') in {f.key for f in index.items}
            and 'month' in value and (value['month'] is None or value['month'] in months)
        ):
            user_change(store, scope, cell={'factor':value['factor'],'month':value['month']})

    component('timeline')(data=data, key='coverage_matrix', on_cell_change=choose)
    if not selected or not selected.get('month'):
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
    if days:
        finance_security_gaps(index, factor, days, f'finance_gaps_{version}_{key}_{month}')


def finance_security_gaps(index, factor, days, scope):
    if factor.source != 'finance' or not index.residual_ref:
        st.caption('该因子的质量索引只绑定到逐日汇总，本版没有可核对的证券级缺失明细。')
        return
    section('缺失证券明细')
    by_day = {r['day']: r for r in days}
    dates = list(by_day)
    first_missing = next((i for i, d in enumerate(dates) if by_day[d]['ok'] < by_day[d]['total']), 0)
    day = st.selectbox('财务交易日', dates, index=first_missing, key=scope + '_day')
    try:
        rows = index.missing_securities(factor.key, by_day[day])
    except SOURCE_ERRORS as exc:
        st.warning('证券级缺失明细待核 · ' + source_issue(exc))
        return
    if rows.empty:
        st.caption('该日无合格样本。' if not by_day[day]['total'] else '该日量价合格的证券均有因子值。')
        return
    query = st.text_input('筛选证券代码或身份', max_chars=64, placeholder='输入代码或身份前缀',
                          key=scope + '_query').strip()
    matches = rows[rows.stock_code.str.startswith(query) | rows.security_id.str.startswith(query)] if query else rows
    st.caption(f'{day} 共 {len(rows):,} 只证券缺失。当前匹配 {len(matches):,} 只，最多显示 100 只。')
    if matches.empty:
        st.info('该交易日没有匹配的缺失证券。')
        return
    grid_table([dict(stock=r.stock_code, sid=r.security_id, period=r.report_period or '—',
                     reason=REASONS.get(r.reason, r.reason)) for r in matches.head(100).itertuples()],
               [('stock', '证券代码'), ('sid', '证券身份'), ('period', '报告期'), ('reason', '缺失原因')])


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
    heading('因子研究', '单因子准入检验、行情公式目录与 PIT 财务因子字典（盘后选股已提升至「今日决策」）。')
    with st.container(key='library_views'):
        view = select(LabStore(settings), "library", "domain", "因子库视图", ["单因子准入", "行情因子与公式", "财务与冻结因子目录", "盘后选股"],
                      kind="radio", label_visibility="collapsed", force=st.session_state.pop('_factor_view',None))
    if view == '盘后选股':
        st.info('日常盘后选股、持仓核对与前瞻跟踪已升级为顶层「今日决策」工作区，以下为兼容快捷视图。')
        from ui.closing_selection import closing_picks
        closing_picks(settings)
        return
    if st.query_params.get('view') == 'closing-picks':
        del st.query_params['view']
    if view == "单因子准入":
        from ui.mining_library import library
        library(settings)
        return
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
    section('财务与冻结因子目录', f'{len(index.items)} 个活跃因子 · 量价合格池覆盖率')
    for label, cards in factor_cards(index.items, index.rows(), index.changes, opened).items():
        section(label)
        st.html('<div class="factor-cards">' + ''.join(cards) + '</div>')
    def toggle():
        change = st.session_state.factor_disclosures.change
        if isinstance(change,dict) and change.get('factor') in {f.key for f in index.items} and type(change.get('open')) is bool:
            user_change(store, scope, **{change['factor']:change['open']})
    component('factor_disclosures')(key='factor_disclosures', data=dict(opened=opened), on_change_change=toggle)
