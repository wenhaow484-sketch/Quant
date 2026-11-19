"""End-of-day market values on the historical membership rows and the exchange clock."""
import numpy as np
import pandas as pd

from .price_volume_features import prepare_factor_table

FACTORS = ('mom_5','mom_10','mom_20','realized_vol_20','amount_ratio_5_20')


def assign_chains(frame, period, previous, codes):
    frame['post_chain'] = period
    if previous is None or not codes:
        return
    # Both actual codes must be in the scope of a same-vintage open/close bridge.
    missing_left = previous.loc[~previous.stock_code.isin(codes),'security_id']
    left = previous.loc[~previous.security_id.isin(missing_left)]
    right = frame[['security_id','stock_code']].drop_duplicates()
    bad = set(right.loc[~right.stock_code.isin(codes),'security_id'])
    inherited = left.loc[~left.security_id.isin(bad)].drop_duplicates('security_id').set_index('security_id').post_chain
    frame['post_chain'] = frame.security_id.map(inherited).fillna(period)


def rolling_factors(con, files, calendar, period):
    sources = dict.fromkeys(('mart','daily_prices','adjusted_close','status_daily'),files)
    prepare_factor_table(con,sources,calendar)
    # The existing amount/volatility implementation enforces consecutive sessions, units,
    # suspension and trade status. Add the historical identity and adjusted-vintage gates.
    momentum = []
    for h in (5,10,20):
        status = f"""case when seq-lag(seq,{h}) over hist != {h} or lag(seq,{h}) over hist is null
                         then 'insufficient_consecutive_history'
                    when count_if(identity_warning) over w{h}>0 then 'historical_identity_conflict'
                    when first_value(post_chain) over w{h} <> post_chain then 'unverified_adjustment_boundary'
                    when count_if(is_suspended is true) over w{h}>0 then 'historical_suspension'
                    when count(is_suspended) over w{h}<>{h+1} then 'unknown_window_status'
                    when count_if(coalesce(isfinite(close_post) and close_post>0,false)) over w{h}<>{h+1}
                         then 'missing_or_invalid_price'
                    when not isfinite(close_post/lag(close_post,{h}) over hist-1) then 'nonfinite_calculation'
                    else 'valid' end"""
        momentum.append(f'{status} as mom_{h}_status,close_post/lag(close_post,{h}) over hist-1 as mom_{h}_raw')
    con.execute('''create temp table market_rolling as select b.*,c.seq,'''+','.join(momentum)+''',
        first_value(post_chain) over w20 != post_chain as crosses_vintage,
        count_if(identity_warning) over w20>0 as vol_identity,
        count_if(identity_warning) over w24>0 as amount_identity
        from read_parquet(?,union_by_name=true,hive_partitioning=false) b join market_clock c using(trade_date)
        window hist as (partition by security_id order by trade_date),
        '''+','.join(f'w{h} as (hist rows between {h} preceding and current row)' for h in (5,10,20,24)),[files])
    first = pd.Timestamp(period+'-01')
    part = con.execute('''select m.* exclude(seq),f.realized_vol_20,f.amount_ratio_5_20,
        f.realized_vol_20_status,f.amount_ratio_5_20_status from market_rolling m
        join factors f using(security_id,stock_code,trade_date) where m.trade_date>=? and m.trade_date<?
        order by m.security_id,m.trade_date''',[first,first+pd.offsets.MonthBegin()]).fetchdf()
    for h in (5,10,20):
        key = f'mom_{h}'
        part[key] = part.pop(key+'_raw').where(part[key+'_status'].eq('valid'))
    for name,mask,reason in [('realized_vol_20',part.pop('crosses_vintage'),'unverified_adjustment_boundary'),
                             ('realized_vol_20',part.pop('vol_identity'),'historical_identity_conflict'),
                             ('amount_ratio_5_20',part.pop('amount_identity'),'historical_identity_conflict')]:
        part.loc[mask,name] = np.nan
        part.loc[mask,name+'_status'] = reason
    return part


def coverage(frame, period):
    counts, daily = {}, []
    eligible = frame.loc[frame.entry_candidate]
    dates = sorted(frame.trade_date.dt.strftime('%Y-%m-%d').unique())
    for factor in FACTORS:
        status = factor+'_status'
        if not frame[status].eq('valid').equals(frame[factor].notna()) or not np.isfinite(frame[factor].dropna()).all():
            raise ValueError('market_status_value_mismatch_'+factor)
        by_date = {(day.strftime('%Y-%m-%d'),reason):int(n) for (day,reason),n in
                   eligible.groupby(['trade_date',status],sort=False).size().items()}
        grouped = {day:{} for day in dates}
        for (day,reason),n in by_date.items():
            grouped[day][reason] = n
        reasons = eligible[status].value_counts().astype(int).to_dict()
        counts[factor] = dict(eligible=len(eligible),valid=reasons.get('valid',0),reasons=reasons)
        for day,reasons in grouped.items():
            daily.append(dict(trade_date=str(day),factor=factor,eligible=sum(reasons.values()),
                              valid=reasons.get('valid',0),reasons=reasons))
    return counts,dict(period=period,daily=daily)
