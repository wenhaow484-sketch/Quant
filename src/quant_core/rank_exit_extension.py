"""Continue a running account into daily releases using a single-vintage price witness."""
import numpy as np
import pandas as pd

from .data_api import read_pinned_parquet

from .closing_selection import ClosingInputs
from .forward_inputs import ReceiptSource, observations
from .forward_shadow_market import MarketReceipts, OHLC
from .post_open_core import consistent_same_bar_adjustment
from .stock_pools import pool_ranks


def frozen_witness(reader, refs, start, end, codes):
    parts = []
    covered = set()
    for ref in refs:
        meta = reader.json(ref)
        params = meta['params']
        if (meta['method'] != 'get_stock_daily_post' or params['start_date'] != start.strftime('%Y%m%d')
                or params['end_date'] != end.strftime('%Y%m%d') or params['fields'] != ['symbol','date',*OHLC]):
            raise ValueError('复权凭据与重放区间或字段不一致')
        covered.update(params['symbol'])
        record = dict(manifest_path=ref['path'],manifest_sha256=ref['sha256'],batch_id=meta['batch_id'])
        _, part = observations(reader,[record],[(meta['method'],params)],{meta['method']:OHLC})[0]
        parts.append(part)
    if not set(codes) <= covered:
        raise ValueError('原账户复权凭据未覆盖新账户所需证券')
    return pd.concat(parts).set_index(['stock_code','trade_date'],verify_integrity=True)


def extend(settings, close, task, book, signal_day, prior, picks, retired, rate, pool, *, witness_refs=None):
    inputs = ClosingInputs(settings, close, task)
    dates = task['dates']
    if (not dates or max(inputs.history) != signal_day.date().isoformat()
            or set(dates) - close['days'].keys() or close['baseline'] != task['baseline']):
        raise ValueError('逐日行情与账户末日未连续绑定')
    # Reconstruct research scores. Only the small union of names the account might
    # own needs a cross-batch price witness. Future membership never enters a daily decision.
    codes = {prior[sid].stock_code for sid in picks} | {h.code for h in book.holdings.values()}
    rankings = {}
    for day in dates:
        full, _ = inputs.ranking(day)
        ranks = pool_ranks(full, pool)
        rankings[day] = ranks[['stock_code','security_id','rank']]
        codes.update(ranks.loc[ranks['rank'].le(book.size), 'stock_code'])
    if witness_refs is None:
        with ReceiptSource(settings) as source:
            receipts = MarketReceipts(source, inputs.reader, {})
            witness = receipts.prices('get_stock_daily_post', OHLC, signal_day, pd.Timestamp(dates[-1]),
                                      sorted(codes), allow_empty=True)
        witness_refs = receipts.references
    else:
        witness = frozen_witness(inputs.reader, witness_refs, signal_day, pd.Timestamp(dates[-1]), codes)
    anchor = read_pinned_parquet(
        inputs.reader.file(inputs.anchor),
        columns=['trade_date', 'stock_code', 'post_chain', 'open_post', 'close_post', 'identity_warning'],
    )
    anchor = anchor.loc[anchor.trade_date.eq(signal_day) & anchor.stock_code.isin(codes)]
    chains = {}
    for row in anchor.itertuples():
        key = row.stock_code, signal_day
        if (not row.identity_warning and pd.notna(row.post_chain) and key in witness.index and
                np.allclose([row.open_post,row.close_post], witness.loc[key,['open','close']].to_numpy(float),
                            rtol=1e-9, atol=0)):
            chains[row.stock_code] = row.post_chain
    columns = ['stock_code','open','high','low','close','open_post','close_post','post_batch','identity_warning',
               'is_suspended','is_st','trade_status_native','limit_up','limit_down','volume_shares']
    evidence = []
    daily_picks = []
    for day in dates:
        date = pd.Timestamp(day)
        ranked = rankings[day]
        group = read_pinned_parquet(inputs.reader.file(close['days'][day]['data']), columns=columns)
        group = group.loc[group.stock_code.isin(codes)].merge(ranked, on='stock_code', validate='one_to_one')
        verified = []
        for row in group.itertuples():
            key = row.stock_code, date
            adjusted = witness.loc[key,OHLC].to_numpy(float) if key in witness.index else np.full(4,np.nan)
            plain = np.array([row.open,row.high,row.low,row.close],dtype=float)
            ok = bool(np.isfinite([adjusted,plain]).all() and (adjusted>0).all() and (plain>0).all()
                      and np.allclose(adjusted[[0,3]], [row.open_post,row.close_post], rtol=1e-9, atol=0)
                      and consistent_same_bar_adjustment(adjusted[None,:],plain[None,:])[0])
            verified.append(ok)
            evidence.append(dict(date=date, stock_code=row.stock_code, post_batch=row.post_batch,
                                 anchor_matches=row.stock_code in chains, daily_matches=ok))
        group['open_post_verified'] = verified
        # A valid witness can start a new investment chain even for a newly listed
        # security. It may inherit an October holding's scale only with an exact anchor.
        group['post_chain'] = [chains.get(c,'witness:'+c) if ok else 'unverified:'+day
                               for c,ok in zip(group.stock_code,verified,strict=True)]
        bars = {row.security_id:row for row in group.itertuples(index=False)}
        book.step(date,signal_day,prior,picks,bars,retired,rate(date))
        top = ranked.loc[ranked['rank'].le(book.size)].sort_values('rank')
        if top['rank'].tolist() != list(range(1,book.size+1)):
            raise ValueError('逐日评分未覆盖四个入选名次 '+day)
        picks = top.security_id.tolist()
        daily_picks.append(top.assign(date=date))
        prior, signal_day = bars, date
    return witness_refs, pd.DataFrame(evidence), pd.concat(daily_picks,ignore_index=True)
