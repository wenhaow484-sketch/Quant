"""研究实验中独立的历史行情报价诊断。"""
import json
import pandas as pd
import streamlit as st

from quant_core.market_factor_diagnostics import BUILTINS, run_diagnostic, saved_diagnostics
from quant_core.config import PROJECT_ROOT
from quant_core.infra.hashing import fingerprint
from quant_core.infra.publication import PublicationReader
from quant_core.data_api import read_pinned_parquet
from ui.report_layout import section


def show_result(settings, report):
    reader = PublicationReader(settings)
    daily, groups = [read_pinned_parquet(reader.file(report['outputs'][name])) for name in ('daily','groups')]
    st.caption(f"行情版本 {report['market']['sha256'][:12]} · 标签截止 {report['cutoff']} · "
               f"{report['horizon']} 个交易日 · {report['groups']} 组")
    labels = {'trade_date':'信号日', 'period':'月份', 'universe':'全池证券日', 'candidates':'可入池证券日',
              'factor_valid':'有效因子', 'labels_observed':'成熟有效标签', 'pairs':'成熟有效配对', 'immature':'未到成熟时点',
              'invalid_mature':'已到期无有效报价', 'no_clock':'缺少标签或到期日',
              'ic':'IC','rank_ic':'RankIC'}
    by_month = daily.assign(period=pd.to_datetime(daily.trade_date).dt.strftime('%Y-%m')).groupby('period')
    counts = ['universe','candidates','factor_valid','labels_observed','pairs','immature','invalid_mature','no_clock']
    monthly = by_month[counts].sum().join(by_month[['ic','rank_ic']].mean())
    monthly['可评价日'] = by_month['rank_ic'].count()
    st.caption('月度 IC 和 RankIC 为可评价交易日的等权均值。每日至少需要 20 对有效报价且截面有差异。')
    st.dataframe(monthly.reset_index().rename(columns=labels), hide_index=True)
    pending = [p for p, v in report['periods'].items() if v['status'].startswith('pending')]
    if pending:
        st.caption('存在待发布输入的月份 · '+'、'.join(pending))
    with st.expander('逐日覆盖与相关系数'):
        st.dataframe(daily[['trade_date']+counts+['ic','rank_ic']].rename(columns=labels), hide_index=True)
    section('分组开盘报价')
    st.caption('第 1 组因子值最高。分组在信号日确定，组内报价为成熟样本均值。累计曲线只连接完整且首尾日期相接的报价，缺口后的完整区间从新起点单独计算。')
    known = groups.dropna(subset=['realization_date','quote_return'])
    if not known.empty:
        returns = known.pivot(index='realization_date', columns='quantile', values='quote_return').mul(100)
        returns.columns = [f'第 {i} 组' for i in returns.columns]
        st.line_chart(returns, x_label='收益实现日', y_label='组均报价收益（%）')
    with st.expander('信号日、入场日和实现日'):
        cols = {'trade_date':'信号日','entry_date':'计划入场日','realization_date':'收益实现日',
                'quantile':'分组','selected':'选入数','observed':'成熟有效数','quote_return':'组均报价收益'}
        st.dataframe(groups[list(cols)].rename(columns=cols), hide_index=True)
    paths = groups.dropna(subset=['quote_nav','realization_date'])
    if paths.empty:
        st.info('所选区间暂无组内全部报价均已成熟的累计路径。')
    else:
        choices = sorted(pd.to_datetime(paths.path_start.unique()))
        origin = st.selectbox('累计报价路径起点', choices,
                              format_func=lambda d:d.strftime('%Y-%m-%d'), key='mf_path_'+report['created'])
        result = paths.loc[paths.path_start.eq(origin)].pivot(index='realization_date',columns='quantile',values='quote_nav')
        result.columns = [f'第 {i} 组' for i in result.columns]
        st.line_chart(result, x_label='收益实现日', y_label='累计报价净值')


def _report_history(settings, selected=None, *, request=None, clear=False):
    saved = saved_diagnostics(settings)
    if not saved:
        return
    section('已保存的行情诊断')
    records = {ref['sha256']: report for ref, report in saved}
    def label(key):
        r = records[key]
        return f"{r['name']} · {r['start']} 至 {r['end']} · {r['horizon']} 日 · {key[:8]}"
    key = "market_diag_saved"
    if clear or st.session_state.get("market_diag_request") != request or st.session_state.get(key) not in records:
        st.session_state.pop(key, None)
    st.session_state["market_diag_request"] = request
    if selected is not None:
        if selected['sha256'] not in records:
            st.warning("新诊断尚未核验，未加载历史数据。")
            return
        st.session_state[key] = selected['sha256']
    chosen = st.selectbox('诊断记录', list(records), format_func=label, key=key, index=None,
                          placeholder="按版本单独查看已保存结果")
    if chosen is not None:
        report = records[chosen]
        st.caption("已保存记录 · " + label(chosen) + " · 只按该记录冻结的参数展示")
        show_result(settings, report)


def _single_gate(settings, market_ref):
    pointer = PROJECT_ROOT / 'research/factors/single_gate_release_20261121.json'
    if not pointer.is_file():
        return
    binding = json.loads(pointer.read_bytes())
    if market_ref['sha256'] != binding['market']:
        return
    reader = PublicationReader(settings)
    with st.expander('单因子准入实验 · IC 和 RankIC 双门槛'):
        try:
            report = reader.json(binding['report'])
            plan = reader.json(report['outputs']['single_gate_20261121.json'])
            if plan['market_sha256'] != report['market'] or report['market'] != binding['market']:
                raise ValueError('实验与所选行情版本不匹配')
        except (ValueError, OSError, KeyError) as exc:
            st.warning(f'单因子准入实验来源待核 · {exc}')
            return
        names = {k: v['name'] for k, v in plan['factors'].items()}
        passed = report['admitted']
        st.write(f"8 项单因子中 {len(passed)} 项通过 20 日筛选" +
                 (' · ' + '、'.join(names[key] for key in passed) if passed else ''))
        st.caption('2013–2023 年逐日等权 IC、RankIC 均须严格大于 0.03。2024 年起单独验证，5 日和 10 日仅供比较。')
        horizon = st.radio('观察收益期限', [5, 10, 20], index=2, horizontal=True,
                           format_func=lambda h:f'{h} 个交易日', key='gate_study_horizon')
        frames = []
        for stage, title in [('screen', '筛选'), ('evaluation', '验证')]:
            rows = pd.DataFrame(report['stages'][stage])
            rows = rows.loc[rows.horizon.eq(horizon) & rows.factor.isin(names)].set_index('factor')
            frames.append(rows[['ic', 'rank_ic']].set_axis([title+' IC', title+' RankIC'], axis=1))
        table = pd.concat(frames, axis=1).reindex(names)
        table.insert(0, '20日准入', ['通过' if key in passed else '未通过' for key in table.index])
        st.dataframe(table.rename(index=names).rename_axis('因子').reset_index(), hide_index=True)
        if report['accounts']:
            model_names = {'equal_rank':'合格因子等权排名', 'best_single':names[passed[0]] + '（共同池）'}
            comparison = []
            for key, account in report['accounts'].items():
                item = next(row for row in report['stages']['evaluation'] if row['factor'] == key)
                comparison.append({'方法':model_names[key], '验证 IC':item['ic'], '验证 RankIC':item['rank_ic'],
                                   '扣费累计收益中位数':f"{account['median_return']:.2%}",
                                   '盈利起点':f"{account['positive']}/21"})
            st.write('同池对照与 Top4 扣费账户')
            st.dataframe(pd.DataFrame(comparison), hide_index=True)
            st.caption('报价验证从 2024 年开始，账户从 2025 年首个开盘运行至 2026-10-30，覆盖 21 个调仓起点。')
        st.caption('实验报告 SHA-256 · ' + binding['report']['sha256'])


def research_page(settings):
    from ui.market_factors import selected_market

    section('历史行情因子诊断')
    view = selected_market(settings, 'research')
    if view is None:
        _report_history(settings)
        return
    ref, market, formulas = view.reference, view.manifest, view.formulas
    _single_gate(settings, ref)
    names = dict(BUILTINS)
    names.update({k:f"{f['name']} · {f['definition']['sha256'][:12]}" for k,f in formulas.items() if f['months']})
    key = st.selectbox('研究因子及公式版本', list(names), format_func=names.get)
    months = sorted(set(market['months']) & (set(formulas[key]['months']) if key in formulas else set(market['months'])))
    submitted, request, clicked = None, None, False
    if months:
        with st.container():
            first = pd.Period(min(market['periods']), freq='M').start_time.date()
            last = pd.Period(max(market['periods']), freq='M').end_time.date()
            # 默认优先展示已发布的早期标签样本，仍允许选择任意行情月份。
            default = next((p for p in months if p == '2018-02'), months[0])
            default_month = pd.Period(default, freq='M')
            a,b,c = st.columns(3)
            start = a.date_input('信号开始日', default_month.start_time.date(), min_value=first, max_value=last)
            end = b.date_input('信号结束日', default_month.end_time.date(), min_value=first, max_value=last)
            today = pd.Timestamp.now(tz='Asia/Shanghai').date()
            as_of = c.date_input('标签观察截止日', today, min_value=min(first,today), max_value=today)
            a,b = st.columns(2)
            horizon = a.selectbox('开盘报价期限（交易日）', (5,10,20), index=2)
            groups = b.selectbox('截面分组数', (5,10))
            request = fingerprint([ref, key, str(start), str(end), str(as_of), horizon, groups])
            clicked = st.button('运行行情因子诊断')
        if clicked:
            try:
                with st.status('逐月核对行情与成熟标签', expanded=True) as status:
                    submitted = run_diagnostic(settings, ref, key, start, end, as_of, horizon, groups,
                                               progress=lambda p:status.write(p))
                    status.update(label='行情因子诊断已保存', state='complete', expanded=False)
            except (ValueError, FileNotFoundError, KeyError) as exc:
                st.error(str(exc))
    _report_history(settings, submitted, request=request, clear=clicked)
