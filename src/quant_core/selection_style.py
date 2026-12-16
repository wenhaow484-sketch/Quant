"""Attribute the frozen account reversal to entry-signal characteristics and dated industries."""
import json
from uuid import uuid4

import duckdb
import numpy as np
import pandas as pd

from .config import PROJECT_ROOT
from .experiment_samples import KEYS
from .lab_data import LabInputs, save_frame, save_json
from .lab_store import source_pins
from .infra.hashing import sha256
from .infra.publication import PublicationReader
from .reference_quality import check_keys
from .security_attribution import ARMS, DAY, KEY
from .selection_industry import confirmed_intervals, retrospective_map, selection_accounts
from .selection_size_control import qualified_sizes


FACTORS = ['mom_5','mom_10','mom_20','bp','ep']
DIMENSIONS = ['size',*FACTORS,'sector']
SIGNAL = ['security_id','signal_date','signal_code']
COMPONENTS = ['common','xgb_only','hash_only','cost']


def pin(name):
    return json.loads((PROJECT_ROOT/'config'/name).read_bytes())


def quintiles(values, days):
    # Exact ties get the same mid-rank. Unknown values have their own group zero.
    clean = values.where(np.isfinite(values))
    groups = clean.groupby(days)
    percentile = (groups.rank(method='average') - .5) / groups.transform('count')
    return (np.floor(5 * percentile) + 1).fillna(0).astype('int8')


def classify(reader, con, data, original, scope, industry):
    size_ref = pin('style_coverage_release_v3.json')['panel']
    size_months = reader.json(size_ref)['months']
    intervals = pd.concat([confirmed_intervals(reader,ref) for ref in industry['receipts']],ignore_index=True)
    sectors = retrospective_map(scope[['date','stock_code']].drop_duplicates(),intervals)
    rows = []
    for month, wanted in scope.groupby(scope.date.dt.strftime('%Y-%m')):
        frame = data.monthly(month,original['spec'])
        sizes = qualified_sizes(reader,con,size_months,month)
        # Denominator is the archived scoring population. Labels never participate.
        scores = con.read_parquet([str(reader.file(ref)) for ref in original['prediction']['parts'][month]]).project(
            'stock_code,security_id,trade_date').df()
        scores = scores.loc[scores.trade_date.isin(wanted.date)]
        scored = frame.loc[frame.trade_date.isin(wanted.date), KEYS+FACTORS]
        joined = scored.merge(scores,on=KEYS,how='outer',validate='one_to_one',indicator=True)
        matches = joined.pop('_merge')
        # The last valuation has no following order. Its exposure ranks can still
        # use that day's frozen score-eligible pool, without fabricating predictions.
        terminal = pd.Timestamp(original['account']['end'])
        allowed = matches.eq('left_only') & joined.trade_date.eq(terminal) & ~scores.trade_date.eq(terminal).any()
        if not (matches.eq('both') | allowed).all():
            raise ValueError('frozen_score_denominator_mismatch: '+month)
        joined = joined.merge(sizes,on=KEYS,how='left',validate='one_to_one')
        for field in ['size',*FACTORS]:
            joined[field] = quintiles(joined[field],joined.trade_date)
        market = sizes.rename(columns={'trade_date':'date','size':'qualified_log_cap'})
        obs = wanted.merge(joined.rename(columns={'trade_date':'date'}),how='left',on=['date','stock_code','security_id'],
                           validate='one_to_one').merge(market,on=['stock_code','security_id','date'],how='left',
                                                       validate='one_to_one')
        rows.append(obs)
    out = pd.concat(rows,ignore_index=True).merge(sectors,on=['date','stock_code'],how='left',validate='many_to_one')
    for field in ['size',*FACTORS]:
        out[field] = out[field].fillna(0).astype('int8')
    out['sector'] = out.sector.fillna('未知')
    return out,size_ref


def tagged_book(holdings, orders):
    buy = orders.loc[orders.status.eq('simulated') & orders.side.eq('buy'),
                     ['phase','date','security_id','signal_date','stock_code']].rename(
                         columns={'date':'entry_date','stock_code':'signal_code'})
    tagged = holdings.merge(buy,on=['phase','entry_date','security_id'],how='left',validate='many_to_one')
    if tagged[SIGNAL].isna().any().any():
        raise ValueError('position_without_original_buy')
    return tagged


def segments(detail, book, fills, dates, arm):
    tag = 'x' if arm=='XGBoost' else 'h'
    other = 'h' if tag=='x' else 'x'
    sign = 1 if tag=='x' else -1
    keys = KEY+['signal_date','signal_code']
    current = book[keys]
    prior = current.assign(date=current.date.map(dict(zip(dates[:-1],dates[1:])))).dropna(subset=['date'])
    opening = detail['traded_open_'+tag].combine_first(detail['traded_open_'+other])
    value = detail['prior_'+tag]
    overnight = ((detail['economic_units_'+tag]*opening-value)/detail['prior_equity_'+tag]).where(
        value.gt(0) & opening.notna(),0.)
    gross = detail['gross_'+tag].fillna(0)
    parts = []
    for stock, exposure, pnl in [(prior,'prior_',overnight),(current,'value_',gross-overnight)]:
        active = detail[exposure+tag].gt(0)
        if pnl.loc[~active].abs().max() > 1e-12:
            raise ValueError('pnl_without_exposure')
        side = np.where(detail.loc[active,exposure+other].gt(0),'common','xgb_only' if tag=='x' else 'hash_only')
        part = detail.loc[active,KEY].assign(component=side,amount=sign*pnl.loc[active])
        parts.append(part.merge(stock,on=KEY,how='left',validate='one_to_one'))
    # Use the owning lot for each fill, including sell and buy on the same opening.
    for side,stock in [('sell',prior),('buy',current)]:
        traded = fills.loc[fills.date.isin(detail.date.unique()) & fills.status.eq('simulated') & fills.side.eq(side)].copy()
        traded = traded.merge(stock,on=KEY,how='left',validate='one_to_one',suffixes=('_order',''))
        if not traded.signal_date_order.eq(traded.signal_date).all():
            raise ValueError('fill_does_not_match_original_buy_signal')
        traded = traded.merge(detail[KEY+['prior_equity_'+tag]],on=KEY,how='left',validate='one_to_one')
        traded['amount'] = -sign*(traded.fee+traded.slippage)/traded['prior_equity_'+tag]
        parts.append(traded[keys+['amount']].assign(component='cost'))
    result = pd.concat(parts,ignore_index=True)
    if result[SIGNAL+['amount']].isna().any().any() or not np.isfinite(result.amount).all():
        raise ValueError('untraceable_stock_contribution')
    return result


def factor_groups(segments, observations, daily):
    tagged = segments.merge(observations.rename(columns={'date':'signal_date','stock_code':'signal_code'}),
                            on=SIGNAL,how='left',validate='many_to_one')
    if tagged[DIMENSIONS].isna().any().any():
        raise ValueError('missing_characteristic_lookup')
    groups = []
    for dimension in DIMENSIONS:
        view = tagged.groupby(DAY+[dimension,'component'],observed=True).amount.sum().reset_index()
        view = view.rename(columns={dimension:'bucket'}).assign(dimension=dimension)
        view['bucket'] = view.bucket.astype(str)
        actual = view.pivot_table(index=DAY,columns='component',values='amount',aggfunc='sum',fill_value=0)
        expected = daily.set_index(DAY)[COMPONENTS].sort_index()
        np.testing.assert_allclose(actual.reindex(index=expected.index,columns=COMPONENTS,fill_value=0),
                                   expected,rtol=0,atol=1e-12)
        groups.append(view)
    return pd.concat(groups,ignore_index=True)


def exposures(nav, book, observations):
    marks = book.merge(observations,on=['date','security_id','stock_code'],how='left',validate='many_to_one')
    if marks[DIMENSIONS].isna().any().any():
        raise ValueError('missing_holding_observation')
    capital = nav[DAY+['cash','equity']].copy()
    marks = marks.merge(capital,on=DAY,validate='many_to_one')
    marks['asset_weight'] = marks.value/marks.equity
    weights = []
    for dim in DIMENSIONS:
        g = marks.groupby(DAY+[dim]).asset_weight.sum().rename('equity_weight').reset_index()
        g = g.rename(columns={dim:'bucket'}).assign(dimension=dim)
        g['bucket'] = g.bucket.astype(str)
        weights.append(g)
    group = marks.groupby(DAY)
    invested = group.value.transform('sum')
    marks['stock_weight'] = marks.value / invested
    marks['cap_cny'] = np.exp(marks.qualified_log_cap)
    marks['squared_weight'] = marks.stock_weight.pow(2)
    marks['top_five'] = marks.stock_weight.where(marks.stock_weight.groupby([marks.phase,marks.date]).rank(
        method='first',ascending=False).le(5),0.)
    stats = marks.groupby(DAY).agg(market_value=('value','sum'),stock_hhi=('squared_weight','sum'),
                                   top5=('top_five','sum'),median_cap_cny=('cap_cny','median'),
                                   positions=('security_id','size')).reset_index()
    stats = capital.merge(stats,on=DAY,how='left',validate='one_to_one')
    stats[['market_value','positions']] = stats[['market_value','positions']].fillna(0)
    np.testing.assert_allclose(stats.market_value+stats.cash,stats.equity,atol=.005,rtol=0)
    return stats,pd.concat(weights,ignore_index=True)


def publish(settings):
    inputs = pin('selection_style_inputs_v1.json')
    reader = PublicationReader(settings)
    history,accounts = selection_accounts(reader)
    source = reader.json(inputs['attribution'])
    industry = reader.json(inputs['industry'])
    control = reader.json(inputs['size_control'])
    if any(record['historical']!=history for record in (source,industry,control)):
        raise ValueError('style_sources_belong_to_different_accounts')
    data = LabInputs(settings,source_pins())
    folder = settings.reports/'selection_style_v1'/uuid4().hex
    folder.mkdir(parents=True)
    with duckdb.connect(config={'threads':2}) as con:
        def load(ref):
            return con.read_parquet(str(reader.file(ref))).df()
        books,orders,navs,scope = {},{},{},[]
        for name,account in accounts.items():
            out = account['account']['outputs']
            orders[name],navs[name] = load(out['orders']),load(out['nav'])
            books[name] = book = tagged_book(load(out['holdings']),orders[name])
            scope.extend([book[['date','security_id','stock_code']].drop_duplicates(),
                          book[SIGNAL].drop_duplicates().rename(columns={'signal_date':'date','signal_code':'stock_code'})])
        dates = pd.DatetimeIndex(sorted(navs[ARMS[0]].date.unique()))
        observations,size_pin = classify(reader,con,data,accounts['XGBoost'],pd.concat(scope).drop_duplicates(),
                                         industry)
        evidence = save_frame(settings,folder,'observations',observations)
        exposure = {}
        for name,account in accounts.items():
            stats,weights = exposures(navs[name],books[name],observations)
            exposure[name] = dict(stats=save_frame(settings,folder,name+'_statistics',stats),
                                  weights=save_frame(settings,folder,name+'_weights',weights))
        quarters = {}
        for period,refs in source['quarters'].items():
            detail,daily = load(refs['details']),load(refs['daily'])
            portions = pd.concat([segments(detail,books[name],orders[name],dates,name) for name in ARMS],
                                 ignore_index=True)
            table = factor_groups(portions,observations,daily)
            summary = table.groupby(['dimension','bucket','component']).amount.sum().mul(10000/len(daily))
            quarters[period] = dict(days=daily.date.nunique(),phase_days=len(daily),
                daily=save_frame(settings,folder,period+'_daily',table),
                summary=save_frame(settings,folder,period+'_groups',summary.rename('basis_points').reset_index()))
            print('Reconciled',period,len(daily),flush=True)
    return save_json(settings,folder,'report',dict(kind='selection_style_v1',historical=history,inputs=inputs,
        industry_pit_verified=industry['source_available_at_verified'],size_panel=size_pin,observations=evidence,
        exposure=exposure,quarters=quarters,days=len(dates),phases=int(navs[ARMS[0]].phase.nunique()),
        feature_policy='signal_day_frozen_candidate_midranks',code_sha256=sha256(__file__),research_ready=False))


def verify(settings):
    reader = PublicationReader(settings)
    report = reader.json(pin('selection_style_release_v1.json'))
    source = reader.json(report['inputs']['attribution'])
    with duckdb.connect() as con:
        for period,refs in report['quarters'].items():
            expected = con.read_parquet(str(reader.file(source['quarters'][period]['daily']))).df().set_index(DAY)
            groups = con.read_parquet(str(reader.file(refs['daily']))).df()
            summary = con.read_parquet(str(reader.file(refs['summary']))).df()
            for dim in DIMENSIONS:
                view = groups.loc[groups.dimension.eq(dim)]
                actual = view.pivot_table(index=DAY,columns='component',values='amount',aggfunc='sum',fill_value=0)
                np.testing.assert_allclose(actual.reindex(index=expected.index,columns=COMPONENTS,fill_value=0),
                                           expected[COMPONENTS],rtol=0,atol=1e-12)
            cols=['dimension','bucket','component']
            a=summary.set_index(cols).basis_points.sort_index()
            b=groups.groupby(cols).amount.sum().mul(10000/len(expected)).sort_index()
            pd.testing.assert_index_equal(a.index,b.index)
            np.testing.assert_allclose(a,b,atol=1e-10,rtol=0)
        for item in report['exposure'].values():
            for ref in item.values():
                reader.file(ref)
        reader.file(report['observations'])
    return {'days':report['days'],'phases':report['phases'],'quarters':len(report['quarters']),
            'dimensions':len(DIMENSIONS),'industry_pit_verified':report['industry_pit_verified']}
