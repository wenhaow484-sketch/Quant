"""Reconcile a frozen eligible population before and after adjusted-price seam verification."""
import json
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
import numpy as np
import pandas as pd

from .infra.hashing import fingerprint
from .config import PROJECT_ROOT
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .market_factor_sources import proven_symbols, read_market_month
from .market_factor_store import KIND as MARKET_KIND
from .infra.publication import update_pointer, write_object
from .market_factor_values import FACTORS
from .infra.artifacts import file_reference
from .infra.publication import PublicationReader


KIND = 'market_factor_seam_audit_v1'
KEYS = ['trade_date', 'security_id', 'stock_code']
TOLERANCE = 1e-12


def baseline_plan():
    return json.loads((PROJECT_ROOT/'config/market_factor_seam_baseline_v1.json').read_bytes())


def _month_key(baseline, month):
    return fingerprint(dict(baseline=baseline, period=month['period'], source_key=month['source_key'],
                            data=month['data'], proofs=month['proofs']))


def implementation():
    names = ['market_seam_audit.py','market_factor_sources.py','return_identity.py','market_factor_values.py']
    return fingerprint({name:sha256(Path(__file__).with_name(name)) for name in names})


LOADED_IMPLEMENTATION = implementation()


def _version_key(input_key, version):
    return fingerprint({'month_key':input_key,'audit_implementation_sha256':version})


def load_audit(settings, market_ref, month, *, version=None):
    """Match an immutable audited monthly partition, also across subsequent market releases."""
    if not (settings.reports/KIND/'months').is_dir():
        return None
    reader = PublicationReader(settings)
    part = reader.json(market_ref)['months'].get(month)
    if not part:
        return None
    base = baseline_plan()['market_release']
    key = _month_key(base, part)
    parent = settings.reports/KIND/'months'/month
    current = version or LOADED_IMPLEMENTATION
    exact = parent/_version_key(key,current)/'receipt.json'
    candidates = [exact]
    if version is None:
        candidates.append(parent/(key+'.json'))
    # Receipts created before per-implementation versioning remain readable.
    candidates.append(parent/key/'receipt.json')
    for receipt in candidates:
        if not receipt.is_file():
            continue
        ref = json.loads(receipt.read_bytes())
        record = reader.json(ref)
        if (record['kind']!=KIND or record['baseline']!=base or record['month_key']!=key or
                record['target_data']!=part['data'] or record['period']!=month or not record['passed'] or
                (receipt==exact and record['audit_implementation_sha256']!=current)):
            raise ValueError('market_seam_audit_sources_mismatch')
        if version is None or record['audit_implementation_sha256']==version:
            return ref, record
    return None


def reconstruct_momentum(frames, calendars, verified):
    """复算21个连续市场日的收盘收益，并逐条边界核对窗口中稳定身份的实际代码。"""
    days = pd.DatetimeIndex(pd.to_datetime([day for calendar in calendars for day in calendar]))
    if not days.is_unique or not days.is_monotonic_increasing:
        raise ValueError('invalid_market_seam_calendar')
    history = pd.concat(frames, ignore_index=True)
    prices = history.close_post.where(history.close_post.gt(0) & np.isfinite(history.close_post)
                                      & history.is_suspended.eq(False).fillna(False)
                                      & history.identity_warning.eq(False).fillna(False))
    clean = history.assign(price=prices).pivot(index='trade_date', columns='security_id', values='price').reindex(days)
    starts = clean.shift(20)
    momentum = clean.div(starts).sub(1).where(clean.rolling(21, min_periods=21).count().eq(21))
    for i, symbols in enumerate(verified):
        pair = pd.concat([frame[['security_id','stock_code']].drop_duplicates() for frame in frames[i:i+2]])
        unproved = pair.loc[~pair.stock_code.isin(symbols),'security_id'].unique()
        first = days.get_loc(pd.Timestamp(calendars[i+1][0]))
        momentum.loc[days[first:first+20], unproved] = np.nan
    target = frames[-1]
    positions = days.get_indexer(target.trade_date)
    stocks = clean.columns.get_indexer(target.security_id)
    if (positions < 0).any() or (stocks < 0).any():
        raise ValueError('reconstruction_anchor_missing_from_calendar')
    opening = pd.Series(days).shift(20).to_numpy()[positions]
    return target[KEYS].assign(start_date=opening, start_close=starts.to_numpy()[positions,stocks],
                               end_close=clean.to_numpy()[positions,stocks],
                               independent_value=momentum.to_numpy()[positions,stocks])


def _history(result, period):
    months = result['months'] | result.get('context_months',{})
    periods = [period]
    previous = pd.Period(period, freq='M')-1
    sessions = 0
    while sessions < 20 and str(previous) in months:
        periods.insert(0, str(previous))
        sessions += len(months[str(previous)]['calendar'])
        previous -= 1
    return periods


def _read_factors(reader, con, month):
    source = reader.file(month['data'])
    cols = KEYS+['entry_candidate','mom_20_status',*FACTORS]
    frame = con.read_parquet(str(source)).project(','.join(cols)).df()
    frame['trade_date'] = pd.to_datetime(frame.trade_date)
    if (frame[KEYS+['entry_candidate']].isna().any().any() or frame.duplicated(['security_id','trade_date']).any()
            or len(frame)!=month['rows'] or int(frame.entry_candidate.sum())!=month['eligible']):
        raise ValueError('market_seam_month_grain_or_denominator_changed')
    return frame


def compare_month(old, new, independent):
    """Full one-to-one joins include ineligible securities; coverage counts use the fixed eligible rows."""
    def matched(left,right):
        rows = left.merge(right,on=KEYS,how='outer',validate='one_to_one',indicator=True, suffixes=('_old','_new'))
        if not rows.pop('_merge').eq('both').all():
            raise ValueError('market_seam_keys_changed')
        return rows

    rows = matched(old, new)
    if not rows.entry_candidate_old.equals(rows.entry_candidate_new):
        raise ValueError('market_seam_candidates_changed')
    rows = matched(rows, independent)
    values = rows.mom_20_new
    residual = (values-rows.independent_value).abs()
    if not values.notna().equals(rows.independent_value.notna()) or residual.gt(TOLERANCE).any():
        raise ValueError('market_seam_momentum_does_not_match_Core')
    pool = rows.loc[rows.entry_candidate_new].copy()
    factors = {}
    for key in FACTORS:
        prior, current = rows[key+'_old'], rows[key+'_new']
        lost = prior.notna() & current.isna()
        tolerance = 0. if key.startswith('mom_') else TOLERANCE
        drift = (prior-current).abs()
        if lost.any() or drift.gt(tolerance).any():
            raise ValueError('market_seam_preexisting_value_changed_'+key)
        a,b = pool[key+'_old'].notna(),pool[key+'_new'].notna()
        factors[key] = dict(before=int(a.sum()),after=int(b.sum()),added=int((~a & b).sum()),
                            lost=0,changed=0,max_common_difference=float(drift.max()) if drift.notna().any() else None)
    old_reason,new_reason = 'mom_20_status_old','mom_20_status_new'
    for reason,value in ((old_reason,'mom_20_old'),(new_reason,'mom_20_new')):
        if not rows[reason].eq('valid').equals(rows[value].notna()):
            raise ValueError('momentum_missing_reason_does_not_match_value')
    transitions = [dict(before=a,after=b,count=int(n)) for (a,b),n in
                   pool.groupby([old_reason,new_reason],observed=True).size().items()]
    a,b = pool.mom_20_old.notna(),pool.mom_20_new.notna()
    daily = pool.assign(before=a,after=b,added=(~a & b)).groupby('trade_date').agg(
        eligible=('security_id','size'),before=('before','sum'),after=('after','sum'),added=('added','sum'))
    daily = daily.reindex(pd.DatetimeIndex(sorted(rows.trade_date.unique())),fill_value=0)
    growth = factors['mom_20']
    seam_added = int((~a & b & pool[old_reason].eq('unverified_adjustment_boundary')).sum())
    stats = dict(**growth, rows=len(rows),eligible=len(pool),unchanged_valid=growth['before'],
                 factors=factors,transitions=transitions,seam_added=seam_added,
                 other_added=growth['added']-seam_added, independent_checked=int(values.notna().sum()),
                 independent_max_absolute_difference=float(residual.max()) if residual.notna().any() else None,
                 remaining={k:int(v) for k,v in pool.loc[~b,new_reason].value_counts().items() if v},
                 daily=[dict(trade_date=str(day.date()),**{k:int(n) for k,n in row.items()})
                        for day,row in daily.iterrows()])
    detail = rows[KEYS+['entry_candidate_new','mom_20_old','mom_20_new',old_reason,new_reason,
                         'start_date','start_close','end_close','independent_value']].rename(
                             columns={'entry_candidate_new':'entry_candidate'})
    return stats, detail.sort_values(KEYS).reset_index(drop=True)


def audit(settings, before, after, periods):
    version = implementation()
    if version!=LOADED_IMPLEMENTATION:
        raise RuntimeError('restart_market_seam_auditor_after_code_change')
    reader = PublicationReader(settings)
    old, new = (reader.json(ref) for ref in (before,after))
    if any(v['kind']!=MARKET_KIND or v['research_ready'] is not False for v in (old,new)):
        raise ValueError('expected_historical_market_release')
    if old['transition']!=new['transition']:
        raise ValueError('market_seam_identity_evidence_changed')
    months = new['months'] | new.get('context_months',{})
    old_months = old['months'] | old.get('context_months',{})
    sources = {p:m['source'] for p,m in months.items()}
    folder = settings.reports/KIND
    @lru_cache(maxsize=3)
    def raw(p):
        frame = read_market_month(reader,p,sources[p],new['transition'])
        return frame[KEYS+['close_post','is_suspended','identity_warning']]

    receipts = {}
    with duckdb.connect(config={'threads':2}) as con:
        for p in periods:
            prior, target = old['months'][p],new['months'][p]
            span = _history(new,p)
            for context in span:
                earlier = old_months.get(context)
                if earlier and any(earlier[k]!=months[context][k] for k in ('source','calendar')):
                    raise ValueError('scope_price_before_after_Core_changed_'+context)
            key = _month_key(before,target)
            parent = folder/'months'/p
            output = parent/_version_key(key,version)
            parent.mkdir(parents=True,exist_ok=True)
            with exclusive_file_lock(parent/(key+'.lock'),timeout=60):
                if output.exists():
                    ref = json.loads((output/'receipt.json').read_bytes())
                    record = reader.json(ref)
                    if (record['month_key']!=key or not record['passed'] or record['baseline']!=before
                            or record['original_data']!=prior['data'] or record['target_data']!=target['data']
                            or record['audit_implementation_sha256']!=version):
                        raise ValueError('existing_market_seam_audit_mismatch')
                    reader.file(prior['data'])
                    reader.file(target['data'])
                    reader.file(record['detail'])
                else:
                    symbols = [proven_symbols(reader,months[r]['proofs'],l,r,sources) for l,r in zip(span,span[1:])]
                    independent = reconstruct_momentum([raw(m) for m in span], [months[m]['calendar'] for m in span], symbols)
                    stats, detail = compare_month(_read_factors(reader,con,prior),_read_factors(reader,con,target),independent)
                    with TemporaryDirectory(dir=parent,prefix='tmp-') as scratch:
                        staging = Path(scratch)/'month'
                        staging.mkdir()
                        data = staging/'security_days.parquet'
                        parquet_new(detail,data)
                        data_ref = file_reference(settings,data)
                        data_ref['path'] = (output/data.name).relative_to(settings.warehouse).as_posix()
                        record = dict(kind=KIND,month_key=key,baseline=before,market=after,period=p,
                                      audit_implementation_sha256=version,
                                      original_data=prior['data'],target_data=target['data'],detail=data_ref,
                                      sources={m:dict(core=sources[m]['base_core'],proofs=months[m]['proofs'])
                                               for m in span},passed=True,**stats)
                        ref = write_object(settings,folder/'records',record)
                        json_new(staging/'receipt.json',ref)
                        staging.rename(output)
                latest = parent/(key+'.json')
                if not latest.exists() or json.loads(latest.read_bytes())!=ref:
                    update_pointer(latest,ref)
            receipts[p] = ref
    return receipts


def publish_audit(settings, target_ref, *, selected_month=None):
    reader = PublicationReader(settings)
    plan = baseline_plan()
    base = plan['market_release']
    before, after = (reader.json(ref)['months'] for ref in (base,target_ref))
    periods = sorted(p for p in before if plan['first_month']<=p<=plan['last_month'])
    if selected_month:
        if selected_month not in periods:
            raise ValueError('month_outside_frozen_seam_audit_population')
        periods = [selected_month]
    else:
        periods.sort(key=lambda p:(p!=plan['priority_month'],p))
    refs = audit(settings,base,target_ref,periods)
    records = [reader.json(ref) for ref in refs.values()]
    totals = {key:sum(row[key] for row in records) for key in
              ('rows','eligible','before','after','added','lost','changed','seam_added','other_added')}
    missing = {}
    for record in records:
        for reason,count in record['remaining'].items():
            missing[reason] = missing.get(reason,0)+count
    if (totals['before']+totals['added']-totals['lost']!=totals['after']
            or totals['eligible']!=totals['after']+sum(missing.values())):
        raise ValueError('market_seam_audit_totals_do_not_reconcile')
    new_months = sorted(p for p in after.keys()-before.keys() if plan['first_month']<=p<=plan['last_month'])
    record = dict(kind=KIND, baseline=base, market=target_ref, months=refs, totals=totals,
                  remaining=missing, added_market_months_outside_fixed_population=new_months, passed=True)
    ref = write_object(settings,settings.reports/KIND/'runs',record)
    return ref, record
