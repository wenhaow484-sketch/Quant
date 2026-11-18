"""Reconcile both published accounts security by security, without changing simulated orders."""
import json
from uuid import uuid4

import duckdb
import numpy as np
import pandas as pd

from .config import PROJECT_ROOT
from .lab_benchmark import planned_buy_mask
from .lab_data import LabInputs, save_frame, save_json
from .lab_implementation import capture_source, confirm_source
from .lab_store import source_pins
from .market_month import file_reference
from .published_experiments import PublicationReader
from .reference_quality import check_keys


DAY = ['phase', 'date']
KEY = DAY + ['security_id']
ARMS = ('XGBoost', 'IdentityHash')
PARTS = ['common', 'xgb_only', 'hash_only', 'cost', 'net']


def stock_days(nav, orders, positions, initial):
    """收盘持仓市值变化加卖出金额减买入金额，费用只在成交日扣一次。"""
    check_keys(nav, DAY)
    check_keys(positions, KEY)
    check_keys(orders, KEY + ['side'])
    nav = nav.sort_values(DAY).set_index(DAY)
    if (not np.isfinite(nav[['cash','equity','costs']]).all().all() or nav.equity.le(0).any()
            or not np.isfinite(positions.value).all() or positions.value.le(0).any()):
        raise ValueError('invalid_account_marks')
    dates = pd.DatetimeIndex(sorted(set(nav.index.get_level_values('date'))))
    if len(nav) != len(dates) * len(nav.index.unique('phase')):
        raise ValueError('incomplete_phase_calendar')
    held = positions.set_index(KEY)[['stock_code','value']]
    previous = positions.copy()
    previous['economic_units'] = previous.entry_basis / previous.entry_post
    if not np.isfinite(previous.economic_units).all() or previous.economic_units.le(0).any():
        raise ValueError('invalid_post_adjusted_position')
    previous['date'] = previous.date.map(dict(zip(dates[:-1], dates[1:])))
    previous = previous.dropna(subset=['date']).set_index(KEY)
    fills = orders.loc[orders.status.eq('simulated')].copy()
    if (not fills.side.isin(['buy','sell']).all() or not np.isfinite(fills[['gross','fee','slippage']]).all().all()
            or fills.gross.le(0).any() or (fills[['fee','slippage']] < 0).any().any()):
        raise ValueError('invalid_fill')
    fills['signed_flow'] = np.where(fills.side.eq('sell'), fills.gross, -fills.gross)
    fills['paid'] = fills.fee + fills.slippage
    if not np.isfinite(fills.post_open).all() or fills.post_open.le(0).any():
        raise ValueError('invalid_executed_open')
    flows = fills.groupby(KEY).agg(flow=('signed_flow','sum'), paid=('paid','sum'), fill_code=('stock_code','last'),
                                   traded_open=('post_open','first'))
    table = held.join(previous[['value','stock_code','economic_units']].rename(columns={'value':'prior','stock_code':'prior_code'}),
                      how='outer').join(flows, how='outer')
    table['stock_code'] = table.stock_code.combine_first(table.fill_code).combine_first(table.prior_code)
    table = table.drop(columns=['fill_code','prior_code'])
    table[['value','prior','flow','paid']] = table[['value','prior','flow','paid']].fillna(0.)
    table['gross_cny'] = table.value - table.prior + table.flow
    sums = table.groupby(level=DAY)[['value','gross_cny','paid','flow']].sum()
    if not sums.index.isin(nav.index).all():
        raise ValueError('ledger_date_outside_account')
    sums = sums.reindex(nav.index, fill_value=0.)
    prior_equity = nav.groupby(level='phase').equity.shift(fill_value=initial)
    prior_cash = nav.groupby(level='phase').cash.shift(fill_value=initial)
    errors = pd.DataFrame({'positions':sums.value + nav.cash - nav.equity, 'cost':sums.paid-nav.costs,
                           'cash':prior_cash+sums.flow-sums.paid-nav.cash,
                           'pnl':sums.gross_cny-sums.paid-(nav.equity-prior_equity)})
    if not np.isfinite(errors).all().all() or errors.abs().max().max() > .005:
        raise ValueError('security_ledger_does_not_balance')
    table = table.join(prior_equity.rename('prior_equity'), on=DAY)
    table['gross'] = table.gross_cny / table.prior_equity
    table['cost'] = -table.paid / table.prior_equity
    table['prior_weight'] = table.prior / table.prior_equity
    daily = (nav.equity/prior_equity - 1).rename('net')
    return table, daily, {k:float(v) for k,v in errors.abs().max().items()}


def pair_days(arms):
    (x, xnet, _), (h, hnet, _) = (arms[name] for name in ARMS)
    if not xnet.index.equals(hnet.index):
        raise ValueError('different_pair_calendar')
    paired = x.add_suffix('_x').join(h.add_suffix('_h'), how='outer')
    paired['stock_code'] = paired.stock_code_x.combine_first(paired.stock_code_h)
    both_filled = paired.traded_open_x.notna() & paired.traded_open_h.notna()
    np.testing.assert_allclose(paired.loc[both_filled,'traded_open_x'],paired.loc[both_filled,'traded_open_h'],rtol=0,atol=0)
    open_price = paired.traded_open_x.combine_first(paired.traded_open_h)
    # 开盘一方退出、另一方接手时，隔夜与日内属于不同账户。有成交时使用已核验的复权开盘拆段。
    # 双方均无成交时，两段的持仓归属相同，直接归整日盈亏即可。
    segments = {}
    for arm in ('x','h'):
        gross=paired['gross_'+arm].fillna(0.)
        prior=paired['prior_'+arm].fillna(0.)
        opening=(paired['economic_units_'+arm]*open_price-prior)/paired['prior_equity_'+arm]
        overnight=opening.where(prior.gt(0) & open_price.notna(),0.)
        segments[arm]=(overnight,gross-overnight)
    for name in PARTS[:3]:
        paired[name]=0.
    for i,amount in enumerate(('prior_','value_')):
        both=paired[amount+'x'].gt(0) & paired[amount+'h'].gt(0)
        gx,gh=segments['x'][i],segments['h'][i]
        paired['common']+=(gx-gh).where(both,0.)
        paired['xgb_only']+=gx.where(~both,0.)
        paired['hash_only']-=gh.where(~both,0.)
    paired['cost'] = paired.cost_x.fillna(0)-paired.cost_h.fillna(0)
    paired['net'] = paired[PARTS[:-1]].sum(axis=1)
    daily = paired.groupby(level=DAY)[PARTS].sum().reindex(xnet.index, fill_value=0.)
    np.testing.assert_allclose(daily.net, xnet-hnet, rtol=0, atol=1e-12)
    return paired.reset_index(), daily.reset_index()


def blocked_quotes(orders, holdings, quotes, cutoff):
    """报价反事实独立保存。被拒买单在实际现金流与持股损益中的贡献为零。"""
    lot = ['phase','security_id','signal_date']
    key = ['security_id','stock_code','signal_date']
    check_keys(quotes, key)
    blocked = orders.loc[orders.status.ne('simulated')].copy()
    blocked = blocked.merge(quotes, how='left', on=key, validate='many_to_one')
    bought = blocked.side.eq('buy')
    qualified = (blocked.valid.eq(True) & blocked.realized.le(cutoff) &
                 blocked.available.dt.tz_convert('Asia/Shanghai').dt.tz_localize(None).lt(cutoff+pd.Timedelta(days=1)) &
                 np.isfinite(blocked.quote_return) & blocked.due_date.eq(blocked.realized))
    buy = (qualified & bought & planned_buy_mask(blocked) & blocked.date.eq(blocked.entry)
           & blocked.units.gt(0) & blocked.ordinary_open.gt(0) & np.isfinite(blocked.ordinary_open))
    blocked['quoted_buy_pnl'] = (blocked.units * blocked.ordinary_open * blocked.quote_return).where(buy)
    # 首次受阻的到期卖单，以原买入核验过的开盘到期报价与最终卖出/可信截止估值比较。
    buys = orders.loc[orders.status.eq('simulated') & orders.side.eq('buy'),lot+['date','gross']].rename(
        columns={'date':'bought_on','gross':'principal'})
    sells = orders.loc[orders.status.eq('simulated') & orders.side.eq('sell'),lot+['date','gross']].rename(
        columns={'date':'sold_on','gross':'sold_value'})
    last = holdings.loc[holdings.date.eq(cutoff) & ~holdings.stale,
                        ['phase','security_id','entry_date','value']].rename(columns={'entry_date':'bought_on','value':'terminal_mark'})
    exits = buys.merge(sells, on=lot, how='left', validate='one_to_one').merge(
        last, on=['phase','security_id','bought_on'], how='left', validate='one_to_one')
    blocked = blocked.merge(exits, on=lot, how='left', validate='many_to_one')
    first = (~bought & qualified & blocked.date.eq(blocked.due_date) & blocked.bought_on.eq(blocked.entry))
    blocked['delayed_exit_vs_quote'] = (blocked.sold_value.combine_first(blocked.terminal_mark)
                                         - blocked.principal*(1+blocked.quote_return)).where(first)
    return blocked


def publish(settings):
    reader = PublicationReader(settings)
    pins = json.loads((PROJECT_ROOT/'config/selection_release_v1.json').read_bytes())
    hist = reader.json(pins['historical'])
    data = LabInputs(settings, source_pins())
    if data.pins != reader.json(hist['sources'][ARMS[0]])['sources']:
        raise ValueError('quote_source_version_mismatch')
    directory = settings.reports/'security_attribution_v1'/uuid4().hex
    directory.mkdir(parents=True)
    source=capture_source(directory)
    cli_path=directory/source['snapshot']/'scripts/security_attribution.py'
    with cli_path.open('xb') as handle:
        handle.write((PROJECT_ROOT/'scripts/security_attribution.py').read_bytes())
    source['cli']=file_reference(settings,cli_path)
    arms, inputs, order_refs, quote_sources, stages, matches = {}, {}, {}, {}, [], {}
    with duckdb.connect(config={'threads':2}) as con:
        def load(ref):
            return con.read_parquet(str(reader.file(ref))).df()
        for name in ARMS:
            item = reader.json(hist['sources'][name])['results'][0]
            account = item['account']
            outputs = account['outputs']
            nav, orders, held = (load(outputs[k]) for k in ('nav','orders','holdings'))
            arms[name] = stock_days(nav, orders, held, account['contract']['initial_cash'])
            if account['contract']['hold_market_days'] != 20:
                raise ValueError('quote_horizon_mismatch')
            order_refs[name] = outputs['orders']
            inputs[name] = (orders, held)
            base = load(account['benchmark']['attribution']).set_index(DAY).sort_index()
            prior = base.groupby(level='phase')[['net_nav','matched_nav','index_nav']].shift(fill_value=1.)
            rate = base[['matched_nav','index_nav']]/prior[['matched_nav','index_nav']]-1.
            matches[name] = rate.matched_nav-rate.index_nav
        paired, daily = pair_days(arms)
        cash_difference = matches[ARMS[0]]-matches[ARMS[1]]
        daily = daily.join(cash_difference.rename('cash'), on=DAY)
        daily['holding_and_fill'] = daily.net-daily.cash-daily.cost
        ratio = daily.assign(q=daily.date.dt.to_period('Q')).groupby('q').net.mean()
        primary = next(p for p in hist['paired'] if p['left']==ARMS[0] and p['right']==ARMS[1])
        if list(ratio.index.astype(str)) != list(primary['quarters']):
            raise ValueError('quarter_coverage_mismatch')
        np.testing.assert_allclose(ratio.to_numpy(), [primary['quarters'][str(q)] for q in ratio.index], rtol=0, atol=1e-12)
        cutoff = daily.date.max()
        for name,(orders,held) in inputs.items():
            subset = orders.loc[orders.status.ne('simulated'),['security_id','stock_code','signal_date']].drop_duplicates()
            frames=[]
            for month,scope in subset.groupby(subset.signal_date.dt.strftime('%Y-%m')):
                ref = reader.json(data.marts[month])['partition']
                quote_sources[month] = ref
                con.register('wanted_keys', scope)
                frames.append(con.execute("""SELECT k.*, m.label_open_post_entry_date AS entry,
                    m.label_open_post_exit_date_20 AS realized, m.label_open_post_valid_20 AS valid,
                    m.label_open_post_20 AS quote_return, m.label_open_post_available_at_20 AS available
                    FROM wanted_keys k LEFT JOIN read_parquet(?) m ON k.security_id=m.security_id
                    AND k.stock_code=m.stock_code AND k.signal_date=m.trade_date""", [str(reader.file(ref))]).df())
            if not frames:
                continue
            quotes = pd.concat(frames, ignore_index=True)
            quotes['available'] = pd.to_datetime(quotes.available, utc=True)
            stages.append(blocked_quotes(orders,held,quotes,cutoff).assign(method=name))
    rejected = pd.concat(stages,ignore_index=True) if stages else pd.DataFrame({'date':pd.Series(dtype='datetime64[ns]')})
    artifacts = {}
    for q, d in daily.groupby(daily.date.dt.to_period('Q')):
        period = str(q)
        dest = directory/period
        dest.mkdir()
        rows = paired.loc[paired.date.dt.to_period('Q').eq(q)]
        securities = rows.groupby('security_id')[PARTS].sum().mul(10000/len(d))
        securities['stock_code'] = rows.sort_values('date').groupby('security_id').stock_code.last()
        securities = securities.reset_index().sort_values(['net','security_id'],ascending=[False,True])
        summary = {c:float(d[c].mean()*10000) for c in PARTS+['cash','holding_and_fill']}
        np.testing.assert_allclose(securities[PARTS].sum(), [summary[c] for c in PARTS], atol=1e-9, rtol=0)
        artifacts[period] = dict(days=d.date.nunique(), phase_days=len(d), basis_points=summary,
            stocks=save_frame(settings,dest,'stocks',securities), daily=save_frame(settings,dest,'daily',d),
            details=save_frame(settings,dest,'stock_days',rows.sort_values(['security_id','phase','date'])),
            blocked=save_frame(settings,dest,'blocked_quotes',rejected.loc[rejected.date.dt.to_period('Q').eq(q)]))
    confirm_source(source)
    report = dict(kind='security_attribution_v1', historical=pins['historical'], study=pins['study'],
                  implementation=save_json(settings,directory,'producer',source),
                  arms=list(ARMS), sources=hist['sources'], order_refs=order_refs, quote_sources=quote_sources,
                  errors_cny={name:a[2] for name,a in arms.items()}, quarters=artifacts,
                  phase_days=len(daily), dates=daily.date.nunique())
    return save_json(settings,directory,'report',report)
