"""Full-history low traded amount replay from pinned market and admission releases."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
import pandas as pd
from .infra.parquet import read_pinned_parquet, parquet_new

from .config import PROJECT_ROOT
from .lab_spec import DEFAULT_ACCOUNT_FEES, fee_calendar, rates
from .lab_store import digest
from .infra.artifacts import json_new
from .infra.hashing import sha256
from .infra.artifacts import file_reference
from .infra.publication import PublicationReader
from .rank_exit import RankAccount, account_stats, reconcile, reentries
from .stock_pools import FULL, MAIN, allowed


PIN = PROJECT_ROOT/'research/factors/factor_mining_release_20261122.json'
FACTOR = 'mine_traded_money'


def month_rows(reader, con, market, panel_ref, month, carried, pool=FULL, factor=FACTOR):
    part = market['months'][month]
    source = part['source']['base_core']
    quality = reader.json(source['quality'])
    if not quality['structural_pass'] or not quality['execution_complete'] or quality['confirmed_pool_omitted_security_days']:
        raise ValueError('执行行情未通过已登记的月度检查 '+month)
    panel = str(reader.file(panel_ref))
    scope = ''
    params = [panel]
    if pool != FULL:
        codes = con.execute('select distinct stock_code from read_parquet(?,hive_partitioning=false)',[panel]).fetchall()
        params.append([c for c, in codes if allowed(c,pool)])
        scope = ' and stock_code in (select unnest(?::varchar[]))'
    if factor not in (FACTOR, 'mine_price_impact', 'mine_distance_low'):
        raise ValueError('未登记的每日排名因子')
    con.execute(f'''create or replace temp table ranking as
        select trade_date,security_id,stock_code,{factor} as score,row_number() over
        (partition by trade_date order by {factor} desc,security_id) as rank
        from read_parquet(?,hive_partitioning=false) where entry_candidate and isfinite({factor})'''+scope,params)
    con.execute('''create or replace temp table chosen as select distinct security_id from ranking where rank<=5
                   union select unnest(?::varchar[])''',[sorted(carried)])
    prices = str(reader.partition(source,'daily_prices'))
    data = str(reader.file(part['data']))
    frame = con.execute('''select m.trade_date,m.security_id,m.stock_code,r.rank,r.score,m.open,m.close,m.open_post,
        (m.open_post>0) as open_post_verified,m.close_post,m.post_chain,m.is_suspended,m.identity_warning,
        m.trade_status_native,m.is_st,m.volume_shares,p.limit_up,p.limit_down
        from read_parquet(?,hive_partitioning=false) m join chosen using(security_id)
        left join ranking r using(security_id,trade_date,stock_code)
        left join read_parquet(?,hive_partitioning=false) p using(stock_code,trade_date)
        order by m.trade_date,r.rank nulls last,m.security_id''',[data,prices]).df()
    if frame.duplicated(['trade_date','security_id']).any():
        raise ValueError('月内稳定身份重复 '+month)
    retired = {r['stock_code']:r['known_delisting_date'] for r in quality.get('known_later_delisted_coverage',[])}
    for key in ('pool_review','lifecycle_addendum'):
        if quality.get(key):
            for fact in reader.json(quality[key]).get('facts_used',[]):
                if fact['kind']=='delisted':
                    if fact['stock_code'] in retired and retired[fact['stock_code']] != fact['date']:
                        raise ValueError('退市事实不一致')
                    retired[fact['stock_code']] = fact['date']
    retired_ids = {}
    for row in frame[['stock_code','security_id']].drop_duplicates().itertuples():
        if row.stock_code in retired:
            retired_ids[row.security_id] = pd.Timestamp(retired[row.stock_code])
    expected = pd.DatetimeIndex(pd.to_datetime(part['calendar']))
    if not pd.DatetimeIndex(frame.trade_date.unique()).equals(expected):
        raise ValueError('排名执行日历与发布不同 '+month)
    return frame, retired_ids


def publish(settings, keep=4, *, pool=FULL, through=None, commission_bps=None, model_ref=None,
            skip_january_april=False):
    if keep not in (4,5):
        raise ValueError('仅登记了前四名基线和保留第五名对照')
    if (pool != FULL or through is not None) and not (pool == MAIN and keep == 4 and (through or model_ref)):
        raise ValueError('权限账户须指定截止日并使用跌出前四规则')
    costs = DEFAULT_ACCOUNT_FEES.copy()
    if skip_january_april and (not through or pool != MAIN or model_ref):
        raise ValueError('月份对照须绑定主板与创业板低成交金额全期账户')
    if commission_bps is not None:
        costs['commission'] = commission_bps / 10000
    rates(costs)
    pins = json.loads(PIN.read_bytes())
    reader = PublicationReader(settings)
    admitted, market = [reader.json(pins[k]) for k in ('admission','market')]
    factor = FACTOR
    if model_ref:
        model = reader.json(model_ref)
        factor = model['factor']
        if (model['kind'] != 'rank_exit_scoring_v1' or model['pool'] != pool or through or
                model['admission'] != pins['admission'] or model['market'] != pins['market']
                or model['expression'] != admitted['factors'][factor]['expression']):
            raise ValueError('评分版本与账户不一致')
    if factor not in admitted['admitted'] or admitted['protocol']['market'] != pins['market']:
        raise ValueError('因子准入与行情版本不一致')
    months = sorted(m for m in market['months'] if m >= '2012-12')
    if months != list(pd.period_range('2012-12',months[-1],freq='M').astype(str)):
        raise ValueError('历史月份不连续')
    code_files = ['rank_exit.py','rank_exit_study.py','top4_portfolio.py','lab_spec.py','backtest_contract.py']
    spec = dict(factor=factor, start='2013-01', stop=months[-1], size=4, keep=keep, initial=1_000_000.,
        market=pins['market'], admission=pins['admission'], costs=costs, stamp_policy='dated_cn_v1',
        decisions='close ranks; next session open; slots and cash before sells; equal cash per free slot',
        missing_rank='outside eligible ranked pool; record rank missing; sale still requires executable quote',
        mark='verified post chain; last trusted mark if unavailable; no assumed delisting recovery',
        ties='stable security ID ascending', reentry_sessions=5, cap_multiple=1.03,
        code={name:sha256(Path(__file__).with_name(name)) for name in code_files})
    if model_ref:
        spec.update(model=model_ref, pool=pool)
        spec['code']['stock_pools.py'] = sha256(Path(__file__).with_name('stock_pools.py'))
        extension = model.get('closing_scores')
        if extension:
            if (extension['market'] != pins['market'] or extension['admission'] != pins['admission']
                    or extension['through'] > '2026-11-27'):
                raise ValueError('续算评分与账户行情或费率区间不匹配')
            spec.update(through=extension['through'],stop=extension['through'][:7],stamp_policy='dated_cn_20261127')
            spec['code']['rank_factor_extension.py'] = sha256(Path(__file__).with_name('rank_factor_extension.py'))
    if through:
        from . import closing_update
        close = closing_update.latest(settings)
        task = closing_update.plan(settings,through=through)
        registered = json.loads((PROJECT_ROOT/'research/factors/rank_exit_release.json').read_bytes())
        original = registered['accounts']['跌出前4名卖出']
        if (not close or close['baseline'] != pins['market'] or task['new'] or
                task['dates'][-1]!=through or max(market['months'][months[-1]]['calendar'])!=reader.json(original)['end']):
            raise ValueError('盘后行情与同区间原账户不匹配')
        spec.update(pool=pool, through=through, stop=through[:7], comparison=original,
                    stamp_policy='dated_cn_20261127', stamp_source='https://one.sse.com.cn/onething/gptz/',
                    closing_days={d:close['days'][d]['data'] for d in task['dates']}, calendars=task['calendars'],
                    historical_scores='as-of reconstruction from signed sessions; not prospective')
        for name in ('rank_exit_extension.py','stock_pools.py','closing_selection.py','market_formula.py','post_open_core.py'):
            spec['code'][name] = sha256(Path(__file__).with_name(name))
    witness_refs = None
    if skip_january_april:
        baseline_ref = registered['accounts'][registered['commission_comparison'][0]]
        baseline_book = reader.json(baseline_ref)
        expected = {k:v for k,v in baseline_book['spec'].items() if k not in ('code','adjustment_witness')}
        if expected != {k:v for k,v in spec.items() if k!='code'}:
            raise ValueError('基准的评分、行情、日期或成交参数与月份实验不同')
        spec.update(no_entry_months=[1,4], entry_comparison=baseline_ref)
        witness_refs = baseline_book['spec']['adjustment_witness']
    parent = settings.reports/'rank_exit_history_v1'
    final = parent/digest(spec)
    if not through and final.exists():
        return file_reference(settings,final/'release.json')
    book = RankAccount(keep, no_entry_months=spec.get('no_entry_months',()))
    rate = fee_calendar(dict(segments=[],fees=costs,stamp_policy=spec['stamp_policy']),pd.DatetimeIndex([]))
    prior, picks, signal_day, retired = {}, [], None, {}
    signals = []
    with duckdb.connect(config={'threads':2}) as con:
        for month in months:
            frame, facts = month_rows(reader,con,market,admitted['panels'][month],month,set(book.holdings)|set(picks),pool,factor)
            if through or model_ref:
                cols = ['trade_date','security_id','stock_code','rank'] + (['score'] if model_ref else [])
                signals.append(frame.loc[frame['rank'].le(book.size), cols]
                               .rename(columns={'trade_date':'date'}))
            for sid, date in facts.items():
                if sid in retired and retired[sid] != date:
                    raise ValueError('跨月退市日期冲突')
                retired[sid] = date
            for day, group in frame.groupby('trade_date',sort=False):
                bars = {row.security_id:row for row in group.itertuples(index=False)}
                if month >= spec['start']:
                    book.step(day,signal_day,prior,picks,bars,retired,rate(day))
                today = group.loc[group['rank'].le(book.size)]
                if today['rank'].tolist() != list(range(1,book.size+1)):
                    raise ValueError('信号未覆盖前四名 '+str(day))
                picks = today.security_id.tolist()
                prior, signal_day = bars, day
            if month.endswith('-12') or month==months[-1]:
                print(month,len(book.nav),len(book.orders),flush=True)
    if model_ref and extension:
        from .rank_factor_extension import extend_account
        signals.append(extend_account(reader,extension,factor,book,signal_day,prior,picks,retired,rate))
    extra = [('selections', pd.concat(signals, ignore_index=True))] if model_ref else []
    if through:
        from .rank_exit_extension import extend
        evidence, checks, selected = extend(settings,close,task,book,signal_day,prior,picks,retired,rate,pool,
                                            witness_refs=witness_refs)
        spec['adjustment_witness'] = evidence
        final = parent/digest(spec)
        if final.exists():
            return file_reference(settings,final/'release.json')
        signals.append(selected)
        extra = [('selections',pd.concat(signals,ignore_index=True)),('price_checks',checks)]
    nav,orders,positions = [pd.DataFrame(x) for x in (book.nav,book.orders,book.positions)]
    reconcile(nav,orders,positions,book.initial,book.size)
    if skip_january_april:
        base_picks = read_pinned_parquet(reader.file(baseline_book['outputs']['selections']))
        pd.testing.assert_frame_equal(base_picks,extra[0][1],check_exact=True)
        base_dates = read_pinned_parquet(reader.file(baseline_book['outputs']['nav']),columns=['date'])
        pd.testing.assert_series_equal(base_dates.date,nav.date)
        if (orders.side.eq('buy') & orders.date.dt.month.isin(book.no_entry_months)).any():
            raise ValueError('限制月份出现买单')
    events = reentries(orders,nav.date)
    annual = []
    opening = book.initial
    for year, sub in nav.groupby(nav.date.dt.year):
        stats = account_stats(sub,orders.loc[orders.date.dt.year.eq(year)],opening)
        ev = events.loc[events.sold.dt.year.eq(year)]
        annual.append(dict(year=int(year),**stats,quick=int(ev.quick.sum()),pair_cost=float(ev.pair_cost.sum())))
        opening = sub.equity.iloc[-1]
    summary = account_stats(nav,orders,book.initial)
    boundary = events.loc[events['rank'].eq(keep+1)]
    for key,ev in [('all',events),('boundary',boundary)]:
        summary[key] = dict(sold=len(ev),quick=int(ev.quick.sum()),fully_observed=int(ev.full_window.sum()),
                            quick_full=int((ev.quick & ev.full_window).sum()),pair_cost=float(ev.pair_cost.sum()))
    summary['stale_at_end'] = float(nav.stale_value.iloc[-1])
    summary['large_fills'] = int((orders.status.eq('simulated') & orders.day_volume_share.gt(.01)).sum())
    summary['fills'] = int(orders.status.eq('simulated').sum())
    periods = {}
    if through:
        for table in (extra[0][1], orders, positions):
            if not table.stock_code.map(lambda c: allowed(c,pool)).all():
                raise ValueError('权限账户出现范围外证券')
        baseline = reader.json(original)
        original_nav = read_pinned_parquet(reader.file(baseline['outputs']['nav']))
        end = pd.Timestamp(baseline['end'])
        overlap = nav.loc[nav.date.le(end)]
        if not overlap.date.reset_index(drop=True).equals(original_nav.date.reset_index(drop=True)):
            raise ValueError('对照账户交易日不一致')
        def metrics(rows, attempts, opening):
            out = account_stats(rows,attempts,opening)
            previous = rows.equity.shift().fillna(opening)
            out['gross_turnover'] = float((rows.gross_traded / previous).sum())
            out['over_day_volume'] = int((attempts.status.eq('simulated') & attempts.day_volume_share.gt(1)).sum())
            out['stale_days'] = int(rows.stale_value.gt(0).sum())
            return out
        extension = nav.loc[nav.date.gt(end)]
        periods = dict(split=baseline['end'], extension_start=str(extension.date.min().date()),
            restricted_overlap=metrics(overlap,orders.loc[orders.date.le(end)],book.initial),
            extension=metrics(extension,orders.loc[orders.date.gt(end)],float(overlap.equity.iloc[-1])),
            total=metrics(nav,orders,book.initial), verified_price_rows=int(checks.daily_matches.sum()),
            price_rows=len(checks), anchored_codes=int(checks.loc[checks.anchor_matches,'stock_code'].nunique()),
            witness_codes=int(checks.stock_code.nunique()), price_batches=int(checks.post_batch.nunique()))
        if baseline['spec']['costs'] == costs:
            original_orders = read_pinned_parquet(reader.file(baseline['outputs']['orders']))
            periods['full_overlap'] = metrics(original_nav,original_orders,book.initial)
    parent.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(dir=parent) as temp:
        staging = Path(temp)/'publication'
        staging.mkdir()
        outputs = {}
        for name,table in [('nav',nav),('orders',orders),('positions',positions),('reentries',events),
                           ('annual',pd.DataFrame(annual)),*extra]:
            path = staging/(name+'.parquet')
            parquet_new(table, path)
            outputs[name] = dict(path=(final/path.name).relative_to(settings.warehouse).as_posix(),sha256=sha256(path))
        report = dict(kind='rank_exit_history_v1', spec=spec,start=str(nav.date.iloc[0].date()),
                      end=str(nav.date.iloc[-1].date()),summary=summary,outputs=outputs)
        if periods:
            report['periods'] = periods
        json_new(staging/'release.json',report)
        staging.rename(final)
    return file_reference(settings,final/'release.json')
