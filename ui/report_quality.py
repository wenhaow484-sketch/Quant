"""Monthly quality matrix, daily drill and catalog from one registry."""

import streamlit as st
from quant_core.lab_store import LabStore
from ui.view_state import disclosure, saved, select, user_change
from ui.navigation import workspace_tabs

from quant_core.workbench_factors import finance_label
from ui.report_layout import component, count, grid_table, pct, section
from quant_core.workbench.reports import REASONS, SOURCE_ERRORS, cached_quality_index, current_finance_version, source_issue


def why_list(why):
    return '；'.join(
        f'{REASONS.get(k, k)} {v:,}' for k, v in sorted(why.items(), key=lambda item: -item[1])
    )


def finance_quality(settings):
    version=current_finance_version()
    index = cached_quality_index(settings, version=version)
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


def factor_records(index):
    """One row per published definition, even when the quality report is incomplete."""
    rows = {row["key"]: row for row in index.rows()}
    records = {}
    for f in index.items:
        row = rows[f.key]
        valid, total = row["valid"], row["total"]
        coverage = pct(valid / total) if valid is not None and total else "来源待核"
        records[f.key] = dict(
            name=f.name, group=f.group, coverage=coverage, version=f.version, unit=f.unit,
            formula=f.formula, fields=f.fields, boundary=f.boundary,
            clock=("已完成的信号日行情，历史信号按北京时间 15:01。"
                   if f.source != "finance" or f.key == "size"
                   else "实际披露次日起可用，信号日查当时版本，主报告从期末起最多 250 天。"),
            sample=f"{count(valid)} / {count(total)} 个证券日",
            change=index.changes.get(f.key) if valid is not None else None,
        )
    return records


def library_page(settings):
    view = workspace_tabs(LabStore(settings), "因子研究")
    if view == "admission":
        from ui.mining_library import library
        library(settings)
        return
    if view == "formulas":
        from ui.market_formula_library import market_library
        market_library(settings)
        return
    finance_library(settings)


def finance_library(settings):
    version = current_finance_version()
    index = cached_quality_index(settings, version=version)
    store = LabStore(settings)
    scope = 'library/' + version
    records = factor_records(index)
    if not records:
        st.info("当前没有可查看的因子。")
        return
    key = select(store, scope, "selected_factor", "查找财务或冻结因子", records,
                 labeler=lambda k: records[k]["group"] + " · " + records[k]["name"])
    item = records[key]
    section("量价合格池覆盖 " + item["coverage"], item["unit"] + " · " + item["version"])
    st.code(item["formula"], language=None)
    if item["coverage"] == "来源待核":
        st.warning("当前版本缺少可核对的覆盖率。")
    with disclosure(store, scope, key, "组成与使用条件") as details:
        if details.open:
            for label, field in (("组成项", "fields"), ("可用时点", "clock"),
                                 ("使用限制", "boundary"), ("有效数", "sample")):
                st.write(f"**{label}**　{item[field]}")
            if change := item["change"]:
                st.write(f"**本轮补缺**　新增 {count(change['added'])}，退出 {count(change['exited'])} 个证券日")
    with st.expander(f"全部因子 · {len(records)}", key="finance_directory", on_change="rerun") as directory:
        if directory.open:
            grid_table(list(records.values()), [("name", "因子"), ("group", "分组"), ("coverage", "覆盖率"),
                                                ("formula", "公式"), ("unit", "单位"), ("version", "版本")])
