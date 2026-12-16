"""Read-only view of the published daily rank-exit account and its source ledgers."""
import json

import pandas as pd
import streamlit as st

from quant_core.config import PROJECT_ROOT
from quant_core.data_api import read_pinned_parquet
from quant_core.lab_spec import BASE_FEE
from quant_core.infra.publication import PublicationReader
from quant_core.stock_pools import FULL, MAIN, LABELS
from ui.components import capacity_risk_banner, provenance_bar
from ui.report_layout import heading, grid_table
from quant_core.workbench.reports import SOURCE_ERRORS, source_issue
from ui.stock_notes import stock_frame


@st.cache_data(max_entries=32)
def _cached_parquet(path: str, digest: str, columns: tuple[str, ...] | None = None) -> pd.DataFrame:
    _ = digest  # 按文件 SHA-256 绑定缓存键
    return read_pinned_parquet(path, columns=columns)

STUDY = 'rank_exit_history_v1'
TITLE = '低成交金额 · 每日排名退出'
INDEX = PROJECT_ROOT/'research/factors/rank_exit_release.json'


def index():
    return json.loads(INDEX.read_bytes())


def rule_key(spec):
    prefix = LABELS[MAIN]+' · ' if spec.get('pool',FULL)==MAIN else ''
    rule = prefix+f'跌出前{spec["keep"]}名卖出'
    commission = spec['costs']['commission']
    if commission != BASE_FEE['commission']:
        rule += f' · 佣金万分之 {commission*10000:g}'
    if spec.get('no_entry_months') == [1,4]:
        rule += ' · 一月和四月不开仓'
    return rule


def account_title(spec):
    title = f"每日看排名 · 跌出前 {spec['keep']} 名卖出" if spec.get('pool',FULL)==FULL else '主板＋创业板 · 跌出前四卖出'
    return title+' · 一月和四月不开仓' if spec.get('no_entry_months') == [1,4] else title


def commission_label(spec):
    rate = spec['costs']['commission']
    return {0.0001:'佣金万一', 0.0003:'佣金万三'}.get(rate, f'佣金万分之 {rate*10000:g}')


def read_account(reader,registered,rule):
    rec = reader.json(registered['accounts'][rule])
    spec = rec['spec']
    if (rec['kind']!=STUDY or spec['factor']!='mine_traded_money' or spec['admission']!=registered['admission']
            or spec.get('pool',FULL) not in LABELS or rule != rule_key(spec)):
        raise ValueError('每日排名账户的版本绑定不一致')
    return rec


def commission_basis(book):
    """Only compare ledgers with identical signals, market inputs and execution assumptions."""
    spec = book['spec']
    terms = {k:v for k,v in spec.items() if k not in ('code','costs')}
    costs = {k:v for k,v in spec['costs'].items() if k != 'commission'}
    engine = {k:v for k,v in spec['code'].items() if k not in ('lab_spec.py','rank_exit_study.py')}
    return (book['start'],book['end'],terms,costs,engine,
            book['outputs']['selections']['sha256'],book['outputs']['price_checks']['sha256'])


def show_commission_comparison(reader, registered, rule, current, orders):
    pair = registered.get('commission_comparison', [])
    if rule not in pair:
        return
    st.subheader('同一账户规则下的佣金对照')
    try:
        if len(pair)!=2 or len(set(pair))!=2:
            raise ValueError('佣金对照须登记两个独立账户')
        rows = []
        for key in pair:
            book = current if key==rule else read_account(reader,registered,key)
            if key!=rule and (commission_basis(book)!=commission_basis(current)
                              or book['spec']['costs']['commission']==current['spec']['costs']['commission']):
                raise ValueError('账本的区间、交易规则或行情不满足单独比较佣金的条件')
            ledger = (
                orders
                if key == rule
                else _cached_parquet(
                    str(reader.file(book['outputs']['orders'])),
                    book['outputs']['orders']['sha256'],
                    ('status', 'gross'),
                )
            )
            costs, stats = book['spec']['costs'], book['summary']
            gross = ledger.loc[ledger.status.eq('simulated'),'gross']
            brokerage = (gross*costs['commission']).clip(lower=costs['minimum']).sum()
            rows.append(dict(fees=commission_label(book['spec']), net=f"{stats['net_return']:+,.2%}",
                             draw=f"{stats['drawdown']:.2%}", equity=f"{stats['end_equity']:,.2f}",
                             brokerage=f"{brokerage:,.2f}"))
    except SOURCE_ERRORS as exc:
        st.warning('佣金对照待核 · '+source_issue(exc))
        return
    grid_table(rows,[('fees','双向佣金'),('net','累计扣费收益'),('draw','最大回撤'),
                     ('equity','期末资产（元）'),('brokerage','累计买卖佣金（元）')])


def report(settings,rule=None):
    registered = index()
    reader = PublicationReader(settings)
    if rule is None:
        rules = list(registered['accounts'])
        rule = st.radio('退出规则',rules,index=rules.index('跌出前4名卖出'),horizontal=True)
        title = TITLE
    else:
        title = None
    rec = read_account(reader,registered,rule)
    show_ledger(reader,rec,title,registered,rule)


def show_ledger(reader,rec,title=None,registered=None,rule=None,score_label='过去 20 日平均成交金额'):
    spec, stats = rec['spec'],rec['summary']
    heading(title or account_title(spec),commission_label(spec)+' · '+rec['start']+' 至 '+rec['end']+' · 全历史模拟')
    provenance_bar(
        dataset=rec.get('kind', STUDY),
        as_of=rec.get('end'),
        sha256=rec['outputs']['orders']['sha256'],
        mode='绑定历史模拟账本',
    )
    st.write(f'每天收盘按{score_label}排序。最多持有 4 只，买入前 4 名，跌出前 {spec["keep"]} 名次日尝试卖出。买入仅用前一收盘已有空位及现金。')
    if spec.get('no_entry_months') == [1,4]:
        st.write('按开盘成交日期判断，一月和四月暂停买入。已有持仓继续按排名卖出和估值，空位从下一个允许买入的交易日开始补。')
    orders = _cached_parquet(str(reader.file(rec['outputs']['orders'])), rec['outputs']['orders']['sha256'])
    fills = orders.loc[orders.status.eq('simulated')]
    over_day = int(fills.day_volume_share.gt(1).sum())
    large_fills = int(stats.get('large_fills', fills.day_volume_share.gt(0.01).sum()))
    stale_at_end = float(stats.get('stale_at_end', 0.0))
    end_equity = float(stats.get('end_equity', spec['initial'] * (1.0 + stats['net_return'])))
    capacity_risk_banner(
        total_fills=len(fills),
        large_fills=large_fills,
        over_day_fills=over_day,
        stale_at_end=stale_at_end,
        end_equity=end_equity,
        in_sample_note='历史区间曾用于因子筛选，非严格独立样本外盲测',
        has_benchmark=False,
    )
    a,b,c,d = st.columns(4)
    a.metric('报价模拟累计扣费收益',f"{stats['net_return']:+,.2%}")
    b.metric('全期最大回撤',f"{stats['drawdown']:.2%}")
    c.metric('费用与滑点合计',f"{stats['costs']:,.0f} 元")
    d.metric('超日量 1% / 超全天量',f"{large_fills:,} / {over_day:,} 笔")
    if registered:
        show_commission_comparison(reader,registered,rule,rec,orders)
    if spec.get('entry_comparison'):
        original = reader.json(spec['entry_comparison'])
        st.subheader('一月和四月不开仓的同条件对照')
        rows = []
        for label, ledger in [('全年允许开仓', original),('一月和四月不开仓', rec)]:
            stats_row = ledger['summary']
            years = (pd.Timestamp(ledger['end'])-pd.Timestamp(ledger['start'])).days / 365.2425
            annualized = (stats_row['end_equity']/ledger['spec']['initial'])**(1/years)-1
            rows.append(dict(rule=label, net=f"{stats_row['net_return']:+,.2%}",
                             annualized=f"{annualized:+.2%}",
                             draw=f"{stats_row['drawdown']:.2%}", equity=f"{stats_row['end_equity']/1e4:,.2f}",
                             cash=f"{stats_row['mean_cash_weight']:.2%}", fills=stats_row['fills'],
                             over=ledger['periods']['total']['over_day_volume']))
        grid_table(rows,[('rule','开仓规则'),('net','累计扣费收益'),('annualized','年化扣费收益'),('draw','最大回撤'),
                         ('equity','期末资产（万元）'),('cash','平均现金占比'),('fills','成交笔数'),('over','超过全天量的成交')])
    outputs = rec['outputs']
    if 'periods' in rec:
        p = rec['periods']
        st.subheader('同区间比较与十一月续算' if 'full_overlap' in p else '分段表现与十一月续算')
        rows = []
        for key,label,period in [('full_overlap','沪深普通 A 股',rec['start']+' 至 '+p['split']),
                                 ('restricted_overlap','主板＋创业板',rec['start']+' 至 '+p['split']),
                                 ('extension','主板＋创业板 · 续算',p['extension_start']+' 至 '+rec['end']),
                                 ('total','主板＋创业板 · 全期',rec['start']+' 至 '+rec['end'])]:
            if key == 'full_overlap' and key not in p:
                continue
            metrics = p[key]
            rows.append(dict(pool=label,period=period,net=f"{metrics['net_return']:+,.2%}",
                draw=f"{metrics['drawdown']:.2%}",turn=f"{metrics['gross_turnover']:,.2f} 倍",
                rejected=metrics['failed'],large=metrics['over_day_volume'],stale=metrics['stale_days']))
        grid_table(rows,[('pool','股票池'),('period','区间'),('net','扣费收益'),('draw','最大回撤'),
                         ('turn','双边累计换手'),('rejected','拒单笔数'),('large','超过全天成交量的成交'),
                         ('stale','沿用较早估值的天数')])
        st.caption(f"续算承接十月底的持仓和现金。逐日报价通过复核 {p['verified_price_rows']}/{p['price_rows']} 个证券日，"
                   f"涉及 {p['price_batches']} 个复权报价批次。双边换手按每日买卖成交额除以上一收盘净资产加总。")
        with st.expander('核对拒单与复权凭据'):
            labels = {'suspended':'停牌','at_or_near_up_limit':'触及或接近涨停价','buy_cap':'开盘报价超过买入限价',
                      'at_or_near_down_limit':'触及或接近跌停价','unverified_adjustment_boundary':'复权衔接待核',
                      'missing_or_unverified_open':'开盘报价待核','missing_membership_or_bar':'缺当日名单或行情'}
            counts = orders.loc[orders.status.ne('simulated'),'status'].value_counts()
            grid_table([dict(reason=labels.get(k,k),n=v) for k,v in counts.items()],[('reason','未成交原因'),('n','笔数')])
            st.caption(f"十月末复权锚点 {p['anchored_codes']}/{p['witness_codes']} 只股票。")
            if p['price_rows']!=p['verified_price_rows'] or p['anchored_codes']!=p['witness_codes']:
                checks = _cached_parquet(
                    str(reader.file(outputs['price_checks'])), outputs['price_checks']['sha256']
                )
                pending = checks.loc[~(checks.anchor_matches & checks.daily_matches)]
                st.dataframe(stock_frame(pending.rename(columns={'date':'日期','stock_code':'证券代码',
                    'anchor_matches':'锚点匹配','daily_matches':'当日报价匹配'})),hide_index=True)

    def table(key):
        return _cached_parquet(str(reader.file(outputs[key])), outputs[key]['sha256'])

    nav = table('nav').set_index('date')
    st.line_chart(nav.equity.div(spec['initial']).rename('扣费净值'))
    annual = table('annual').rename(columns={'year':'年份','net_return':'年度扣费收益','drawdown':'年内最大回撤',
        'costs':'费用及滑点（元）','quick':'五日内买回次数','pair_cost':'买卖两笔成本（元）','failed':'未成交订单'})
    for col in ('年度扣费收益','年内最大回撤'):
        annual[col] = annual[col].map('{:+.2%}'.format)
    st.subheader('逐年表现')
    st.dataframe(annual[['年份','年度扣费收益','年内最大回撤','费用及滑点（元）','五日内买回次数','未成交订单']],
                 hide_index=True,width='stretch')
    bound = stats['boundary']
    st.subheader('卖出后五个交易日内买回')
    st.write(f"在第 {spec['keep']+1} 名卖出且可完整观察五日的 {bound['fully_observed']} 次中，"
             f"有 {bound['quick_full']} 次买回同一证券。全期所有退出中快速买回 {stats['all']['quick']} 次。")
    st.caption('两笔成本为卖出与再次买入的手续费、卖出印花税和滑点之和。实际多付或节省的金额需用对照账户估计。')
    year = st.selectbox('明细年份',sorted(annual['年份'],reverse=True))
    view = st.radio('账本明细',['买回记录','逐笔订单','每日持仓'],horizontal=True)
    key,col = {'买回记录':('reentries','sold'),'逐笔订单':('orders','date'),'每日持仓':('positions','date')}[view]
    frame = orders if key=='orders' else table(key)
    frame = frame.loc[frame[col].dt.year.eq(year)]
    if key=='reentries':
        frame = frame.loc[frame.quick]
    names = {'date':'交易日','signal_date':'信号日','stock_code':'代码','sold':'卖出日','bought_again':'买回日',
             'rank':'信号日排名','sessions':'间隔交易日','pair_cost':'两笔成本（元）','status':'执行结果','side':'方向',
             'gross':'成交金额','fee':'费用','slippage':'滑点金额','prior_slots':'盘前空位','entry_date':'买入日',
             'value':'收盘市值','mark_date':'估值来源日','day_volume_share':'占全天成交量比例'}
    st.dataframe(stock_frame(frame[[k for k in names if k in frame]].rename(columns=names)),hide_index=True,width='stretch')
    with st.expander('成交假设与结果边界'):
        costs = spec['costs']
        st.write('初始 100 万元，买入限价为前收盘价的 103%，按开盘价模拟整笔成交。'
                 f"双向佣金万分之 {costs['commission']*10000:g}，每笔最低 {costs['minimum']:g} 元，"
                 f"卖出印花税按历史日期，单边滑点 {costs['slippage']*10000:g} 个基点。"
                 '买单在收盘后按空位均分已有现金，未成交不临时换票。'
                 '评分缺失或当天不再入池也会触发退出尝试。停牌、价格限制或缺少可信开盘报价可阻止成交。')
        st.write(f"共 {stats['fills']:,} 笔成交，其中 {stats['large_fills']:,} 笔折算股数超过当天总成交股数的 1%。"
                 f"日线开盘价不能证明竞价容量。期末沿用较早估值的持仓金额为 {stats['stale_at_end']:,.0f} 元。")
        st.caption('2012 年提供回看数据。历史曾用于因子筛选，本页展示固定规则的历史模拟。')
