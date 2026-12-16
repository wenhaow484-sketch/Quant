"""Score received closing bars on the frozen monthly adjusted-price scale."""
from pathlib import Path

import numpy as np
import pandas as pd

from .data_api import read_pinned_parquet

from . import closing_update
from .forward_inputs import ReceiptSource
from .forward_shadow_market import MarketReceipts, OHLC
from .lab_store import digest
from .infra.hashing import sha256
from .infra.parquet import save_partition
from .market_formula import compile_formula, evaluate_formula, INTERPRETER_SHA256
from .post_open_core import consistent_same_bar_adjustment
from .stock_pools import MAIN, allowed


def closing_scores(settings, reader, pins, admission, factors, through):
    task = closing_update.plan(settings, through=through)
    close = closing_update.latest(settings)
    if not close or task['new'] or task['dates'][-1] != through or close['baseline'] != pins['market']:
        raise ValueError('缺少同源的盘后交易日')
    market = reader.json(pins['market'])
    calendar = [d for m in sorted(market['months']) for d in market['months'][m]['calendar']]
    formulas = {f:compile_formula(admission['factors'][f]['expression']) for f in factors}
    warm = calendar[-(max(v.lookback for v in formulas.values())+1):]
    anchor_day = pd.Timestamp(warm[-1])
    flags = ['identity_warning','entry_candidate','is_suspended','trade_status_native','units_verified']
    fields = ['stock_code','trade_date','open_post','close_post','amount_cny', *flags]
    def load(ref, cols):
        frame = read_pinned_parquet(reader.file(ref), columns=cols)
        return frame.loc[frame.stock_code.map(lambda c: allowed(c,MAIN))].copy()
    history = pd.concat([load(market['months'][month]['data'],fields+['security_id','post_chain'])
                         for month in sorted({d[:7] for d in warm})],ignore_index=True)
    history = history.loc[history.trade_date.ge(pd.Timestamp(warm[0]))]
    anchor = history.loc[history.trade_date.eq(anchor_day)].set_index('stock_code',verify_integrity=True)
    day_refs = {d:close['days'][d]['data'] for d in task['dates']}
    parts = []
    for d,ref in day_refs.items():
        part = load(ref,fields+OHLC+['is_st','volume_shares','limit_up','limit_down'])
        if not part.trade_date.eq(pd.Timestamp(d)).all():
            raise ValueError('盘后版本交易日不符')
        parts.append(part)
    recent = pd.concat(parts,ignore_index=True)
    # The closing membership flag includes traded ST shares. Apply the same
    # eligibility expression as the monthly market_factor_sources partition.
    recent['entry_candidate'] = (recent.entry_candidate.eq(True) & recent.is_st.eq(False)
                                 & recent.is_suspended.eq(False) & recent.identity_warning.eq(False)).fillna(False)
    codes = sorted(set(anchor.index) | set(recent.stock_code))
    with ReceiptSource(settings) as source:
        market_receipts = MarketReceipts(source,reader,{})
        witness = market_receipts.prices('get_stock_daily_post',OHLC,anchor_day,pd.Timestamp(through),
                                         codes,allow_empty=True)
    anchor_witness = witness.xs(anchor_day,level='trade_date').reindex(anchor.index)
    matched = (np.isclose(anchor.open_post,anchor_witness.open,rtol=1e-9,atol=0) &
               np.isclose(anchor.close_post,anchor_witness.close,rtol=1e-9,atol=0) &
               anchor.identity_warning.eq(False) & anchor.post_chain.notna())
    indexed = recent.set_index(['stock_code','trade_date'],verify_integrity=True)
    adjusted = witness.reindex(indexed.index)[OHLC].to_numpy(dtype=float)
    plain = indexed[OHLC].to_numpy(dtype=float)
    ok = (np.isfinite(adjusted).all(axis=1) & np.isfinite(plain).all(axis=1) &
          (adjusted>0).all(axis=1) & (plain>0).all(axis=1) &
          np.isclose(indexed.open_post,adjusted[:,0],rtol=1e-9,atol=0) &
          np.isclose(indexed.close_post,adjusted[:,3],rtol=1e-9,atol=0))
    ok[ok] = consistent_same_bar_adjustment(adjusted[ok],plain[ok])
    recent['open_post_verified'] = ok
    recent['security_id'] = recent.stock_code.map(anchor.security_id).fillna(recent.stock_code)
    recent['post_chain'] = recent.stock_code.map(anchor.loc[matched,'post_chain']).fillna('nov:'+recent.stock_code).where(ok)
    combined = pd.concat([history,recent],ignore_index=True)
    base_ref = admission['panels'][warm[-1][:7]]
    original = load(base_ref,['stock_code','trade_date',*factors])
    original = original.loc[original.trade_date.eq(anchor_day)].set_index('stock_code')
    for factor,formula in formulas.items():
        scored = evaluate_formula(formula,combined,warm+task['dates'])
        boundary = scored.loc[scored.trade_date.eq(anchor_day)].set_index('stock_code').value.reindex(original.index)
        np.testing.assert_allclose(boundary,original[factor],atol=1e-9,rtol=1e-9,equal_nan=True)
        recent = recent.merge(scored[['trade_date','stock_code','value']].rename(columns={'value':factor}),
                              on=['trade_date','stock_code'],validate='one_to_one',how='left')
        if recent.loc[recent[factor].notna(),['is_st','is_suspended','identity_warning']].ne(False).any().any():
            raise ValueError('盘后分数含禁入证券')
    provenance = dict(through=through,dates=task['dates'],market=pins['market'],admission=pins['admission'],
                      bars=day_refs,calendar=task['calendars'],witness=market_receipts.references,
                      anchors=int(matched.sum()),verified_rows=int(ok.sum()),rows=len(recent),
                      implementation=sha256(Path(__file__)),interpreter=INTERPRETER_SHA256)
    path = settings.mart/'rank_factor_closing_v1'/digest(provenance)/'scores.parquet'
    return provenance | {'data':save_partition(settings,recent,path)}


def extend_account(reader, extension, factor, book, signal_day, prior, picks, retired, rate):
    frame = read_pinned_parquet(reader.file(extension['data']))
    selections = []
    if frame.trade_date.min() <= signal_day or frame.trade_date.max() != pd.Timestamp(extension['through']):
        raise ValueError('账户续算日期与评分版本不符')
    for day, rows in frame.groupby('trade_date',sort=True):
        rows = rows.sort_values([factor,'security_id'],ascending=[False,True]).assign(score=lambda v:v[factor])
        rows['rank'] = np.arange(1,len(rows)+1,dtype=float)
        rows.loc[rows.score.isna(),'rank'] = np.nan
        needed = set(prior) | set(book.holdings) | set(picks)
        top = rows.loc[rows['rank'].le(book.size)]
        if len(top) != book.size:
            raise ValueError('续算信号缺少前四名')
        subset = rows.loc[rows.security_id.isin(needed) | rows['rank'].le(book.size)]
        bars = {r.security_id:r for r in subset.itertuples(index=False)}
        book.step(day,signal_day,prior,picks,bars,retired,rate(day))
        picks = top.security_id.tolist()
        keep = set(book.holdings) | set(picks)
        prior = {sid:b for sid,b in bars.items() if sid in keep}
        signal_day = day
        selections.append(top[['trade_date','security_id','stock_code','rank','score']].rename(columns={'trade_date':'date'}))
    return pd.concat(selections,ignore_index=True)
