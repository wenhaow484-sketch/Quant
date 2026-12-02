"""Workbench close sheet. All prices and ranks come from a pinned publication."""
import pandas as pd
import streamlit as st

from quant_core.closing_holdings import holding_report, parse_codes, save_holdings
from quant_core.closing_selection import latest, read_day
from quant_core.closing_update import latest as latest_quotes
from quant_core.lab_store import LabStore
from quant_core.stock_names import annotate, names_for_display
from quant_core.stock_pools import LABELS
from quant_core.universe_rules import closing_freshness_status
from ui.components import provenance_bar
from ui.report_layout import facts, grid_table, section


TIMING = {'before_open': '下次开盘前已留档', 'reconstructed': '事后补算', 'calendar_pending': '下一交易日历待核'}
POSITION = {'fell_out': '刚跌出前四', 'outside': '排在前四以外', 'inside': '在前四', 'unranked': '今日无有效排名'}
QUOTE = {'quoted': '有报价', 'missing': '缺当日报价', 'suspended': '停牌', 'identity_pending': '证券身份待核',
         'price_pending': '价格缺项', 'status_pending': '交易状态待核', 'volume_pending': '无有效成交量',
         'limit_up_open': '开盘涨停'}
REASON = {'outside_candidate_pool': '不在候选池', 'insufficient_contiguous_history': '连续行情不足',
          'invalid_window_input': '窗口中有停牌或无效数据', 'absent_from_pool': '当日名单无此代码',
          'invalid_log_domain': '平均成交额非正', 'units_unverified': '量额单位待核',
          'identity_unverified': '身份待核', 'invalid_field': '成交额缺失或无效','outside_permission':'权限范围外',
          'unknown_or_nontrading_state': '交易状态待核', 'suspension_or_unknown_status': '停牌或状态待核'}


def signed(value):
    return '—' if value is None else f'{value:+.2%}'


def _positions(store, signal, snapshot, checks, editable):
    day = signal['signal_date']
    if snapshot:
        stamp = pd.Timestamp(snapshot['recorded_at']).tz_convert('Asia/Shanghai')
        st.caption(f"持仓生效日 {snapshot['effective_day']} · 登记于 {stamp:%Y-%m-%d %H:%M} · 有变动时再更新")
        if checks:
            rows = [dict(stock=c['stock_code'], before=c['previous'] or '—', rank=c['rank'] or '—',
                         state=POSITION[c['state']] if c['rank'] else REASON.get(c['reason'], '缺少有效评分'))
                    for c in checks]
            grid_table(rows, [('stock','登记持仓'), ('before','昨日排名'), ('rank','今日排名'), ('state','前四检查')])
        else:
            st.write('这份登记为空仓。')
    else:
        st.info('这一天还没有持仓登记，暂时无法判断哪些持仓掉出前四。')
    if editable:
        version = snapshot['id'] if snapshot else 0
        has_existing = bool(snapshot and snapshot['codes'])
        editor = st.expander('登记或修改持仓') if snapshot else st.container()
        with editor:
            with st.form(f'closing_holdings_{day}_{version}'):
                codes = st.text_area(f'{day} 收盘持仓代码', value=' '.join(snapshot['codes']) if snapshot else '',
                                     placeholder='如 000001.SZ、600000.SH', max_chars=4000,
                                     help='用空格、逗号或换行分隔。若原有持仓需清空，请勾选下方确认框。')
                confirm_clear = (
                    st.checkbox('确认清空全部已登记持仓（防止误删）', value=False)
                    if has_existing
                    else True
                )
                if st.form_submit_button('保存持仓'):
                    try:
                        parsed = parse_codes(codes)
                        if has_existing and not parsed and not confirm_clear:
                            raise ValueError('检测到提交为空仓，请先勾选“确认清空全部已登记持仓”后再保存。')
                        save_holdings(store, day, codes, version)
                    except ValueError as exc:
                        st.error(str(exc))
                    else:
                        names = names_for_display(store.settings)
                        preview = '、'.join(annotate(c, names) for c in parsed) if parsed else '空仓'
                        st.success(f'已保存持仓：{preview}')
                        st.rerun()


def _previous(review):
    if not review:
        st.info('上一交易日尚无已保存的榜单。')
        return
    source = '开盘前已留档' if review['sealed_before_open'] else '事后补算'
    section('昨日名单今天的表现', f"{review['signal_date']} 榜单 · {source}")
    n = len(review['rows'])
    intra, daily = [review['summary'][k] for k in ('intraday', 'daily')]
    facts([('开盘到收盘 · 有报价等权', signed(intra['mean'])), ('昨收到收盘 · 有报价等权', signed(daily['mean'])),
           ('开盘到收盘上涨', f"{intra['advances']} / {intra['valid']} 只有报价"),
           ('有效报价 · 日内 / 全天', f"{intra['valid']} / {n} 只 · {daily['valid']} / {n} 只")])
    rows = [dict(rank=r['rank'], code=r['stock_code'], day=signed(r['intraday']), full=signed(r['daily']),
                 state=QUOTE[r['quote_state']]) for r in review['rows']]
    grid_table(rows, [('rank','昨排名'), ('code','证券代码'), ('day','开盘至收盘'), ('full','相对昨收'), ('state','报价')])
    st.caption('两列均为报价涨跌。开盘至收盘只含日内变动，相对供应商昨收的涨跌含隔夜变动。'
               '均值按各列有值的股票等权计算，缺报价的股票保留在表内。收益未扣费用，开盘成交情况未知。')


def closing_picks(settings):
    section('低成交金额 · 盘后选股')
    pool = st.radio('股票池', list(LABELS),format_func=LABELS.get,horizontal=True,key='closing_picks_pool')
    archive = latest(settings,pool)
    if not archive:
        st.info('盘后任务尚未发布首份榜单。')
        return
    close = latest_quotes(settings)
    cal_days = None
    try:
        from quant_core.closing_update import plan as closing_plan
        from quant_core.market_cache import calendar_days as load_calendar_days
        from quant_core.published_experiments import PublicationReader

        task = closing_plan(settings)
        if task and task.get('calendars'):
            reader = PublicationReader(settings)
            collected = []
            for ref in task['calendars'].values():
                if isinstance(ref, dict) and 'path' in ref and 'sha256' in ref:
                    collected.extend(load_calendar_days(reader.file(ref)))
            if collected:
                cal_days = sorted({str(d)[:10] for d in collected})
    except Exception:
        cal_days = None
    freshness = closing_freshness_status(
        close['as_of'] if close else None,
        archive['as_of'],
        calendar_days=cal_days,
    )
    if freshness['level'] == 'stale':
        st.error(freshness['message'])
    elif freshness['level'] == 'warning':
        st.warning(freshness['message'])
    dates = sorted(archive['days'], reverse=True)
    day = st.selectbox('榜单交易日', dates, key='closing_picks_day_'+pool)
    signal, review = read_day(settings, archive, day)
    store = LabStore(settings)
    snapshot, checks = holding_report(store, archive, signal, review)
    stamp = pd.Timestamp(signal['sealed_at']).tz_convert('Asia/Shanghai')
    provenance_bar(
        dataset=f'low_amount_closing_v1/{pool}',
        as_of=day,
        generated_at=f'{stamp:%Y-%m-%d %H:%M} CST',
        sha256=archive['days'][day]['signal']['sha256'],
        mode=TIMING[signal['timing']],
    )
    st.caption(f"{day} 收盘榜单 · {TIMING[signal['timing']]} · 实际生成于北京时间 {stamp:%Y-%m-%d %H:%M}"
               + (f" · 下一交易日 {signal['next_session']}" if signal['next_session'] else ''))
    if close and any(d in close['days'] and close['days'][d]['data'] != ref
                     for d, ref in signal['sources']['partitions'].items()):
        st.caption('该日排名的输入分区已有更新。此处保留首次发布的名单，昨日收益采用已核验的评价行情。')
    dropped = sum(c['state'] == 'fell_out' for c in checks)
    outside = sum(c['state'] in ('fell_out', 'outside') for c in checks)
    review_label = '昨日榜单 · 今日开盘至收盘均值'
    if review and not review['sealed_before_open']:
        review_label = '昨日补算榜 · 今日开盘至收盘均值'
    facts([('当日可评分', f"{signal['ranked']:,} / {signal['rows']:,} 只"),
           ('持仓刚跌出前四', ('等待登记' if snapshot is None else '暂无昨日榜单' if not review
                              else f'{dropped} 只 · 当前前四以外 {outside} 只')),
           (review_label,
            (f"{signed(review['summary']['intraday']['mean'])}（{review['summary']['intraday']['valid']}/{len(review['rows'])}）"
             if review else '暂无昨日榜单'))])
    tab = st.radio('盘后明细', ['今日前十', '我的持仓', '昨日收益'], horizontal=True, key='closing_picks_panel')
    if tab == '我的持仓':
        _positions(store, signal, snapshot, checks, day == dates[0] and close and day == close['as_of'])
    elif tab == '昨日收益':
        _previous(review)
    else:
        rows = [dict(rank=r['rank'], code=r['stock_code'], amount=f"{r['mean_amount_cny']/10000:,.2f}",
                     score=f"{r['score']:.6f}") for r in signal['top']]
        grid_table(rows, [('rank','排名'), ('code','证券代码'), ('amount','20 日均成交额（万元）'), ('score','因子分数')])
        st.caption(f'在{LABELS[pool]}中，连续 20 个交易日的平均成交额越低，排名越靠前。'
                   '剔除 ST、停牌和窗口缺数，同分按稳定证券身份排序。')
        with st.expander('复制前十代码'):
            st.code('\n'.join(r['stock_code'] for r in signal['top']),language=None)
    with st.expander('核对发布版本'):
        st.caption(f"信号 {archive['days'][day]['signal']['sha256']} · 日期窗口 "
                   f"{signal['sources']['window'][0]} 至 {day}")
        if review:
            st.caption(f"昨日原榜 {review['signal']['sha256']} · 评价行情 {review['quotes']['sha256']}")
