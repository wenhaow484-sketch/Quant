"""Append-only, versioned market-factor partitions independent of finance and labels."""
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .early_warmup import PERIOD as WARMUP_PERIOD
from .lake import json_new, parquet_new, sha256
from .locking import exclusive_file_lock
from .market_factor_sources import calendar_for, history_sources, proven_symbols, read_market_month
from .market_factor_values import FACTORS, assign_chains, coverage, rolling_factors
from .market_month import file_reference
from .published_experiments import PublicationReader

KIND = 'market_factor_history_v1'


def producer():
    names = ('market_factor_sources.py','market_factor_values.py','market_factor_store.py','price_volume_features.py')
    return {name:sha256(Path(__file__).with_name(name)) for name in names}


LOADED_PRODUCER = producer()


def current_market(settings):
    path = settings.reports/KIND/'current.json'
    if not path.exists():
        return None,None
    ref = json.loads(path.read_bytes())
    body = PublicationReader(settings).json(ref)
    if body['kind']!=KIND or body['research_ready'] is not False:
        raise ValueError('market_factor_release_kind_mismatch')
    return ref,body


def write_object(settings, folder, value):
    folder.mkdir(parents=True,exist_ok=True)
    contents = json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode('utf8')
    digest = hashlib.sha256(contents).hexdigest()
    path = folder/(digest+'.json')
    if not path.exists():
        with NamedTemporaryFile(dir=folder,delete=False) as f:
            f.write(contents)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.replace(f.name,path)
        finally:
            Path(f.name).unlink(missing_ok=True)
    if sha256(path)!=digest:
        raise ValueError('market_immutable_object_hash_mismatch')
    return file_reference(settings,path)


def update_pointer(path, value):
    with NamedTemporaryFile(dir=path.parent,mode='w',encoding='utf8',delete=False) as f:
        json.dump(value,f)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.replace(f.name,path)
    finally:
        Path(f.name).unlink(missing_ok=True)


def load_receipt(reader, path, source_key):
    if not path.exists():
        return None
    receipt = reader.json(json.loads(path.read_bytes()))
    if receipt['source_key']!=source_key:
        raise ValueError('market_month_cache_mismatch')
    reader.file(receipt['data'])
    reader.file(receipt['quality'])
    reader.file(receipt['inputs'])
    return receipt


def publish_month(reader, folder, period, sources, proofs, transition, implementation, calendars, built):
    settings = reader.settings
    source = sources[period]
    history = []
    cursor = pd.Period(period,freq='M')-1
    while str(cursor) in built and sum(len(calendars[m][0]) for m in history)<24:
        history.insert(0,str(cursor))
        cursor-=1
    prev = history[-1] if history else None
    cal, next_day = calendars[period]
    forward = str(pd.Period(period,freq='M')+1)
    if forward in calendars:
        following_first = calendars[forward][0][0]
        if next_day and next_day!=following_first:
            raise ValueError('market_calendars_disagree_on_next_session')
        next_day = following_first
    dependencies = dict(period=period,source=source,implementation=implementation,
                        previous_inputs=[built[m]['inputs'] for m in history],
                        calendar=cal, next_day=next_day, proofs=proofs,transition=transition)
    # Only window input values affect the calculation. A newly accepted distant month
    # can change a prior receipt path while leaving its bytes exactly identical.
    key = fingerprint(dependencies | {'previous_inputs':[r['sha256'] for r in dependencies['previous_inputs']]})
    receipt_path = folder/'completed'/(key+'.json')
    saved = load_receipt(reader,receipt_path,key)
    if saved:
        return saved
    objects = settings.mart/KIND/'partitions'/period
    inputs_path = objects/(key+'-inputs.parquet')
    frame = read_market_month(reader,period,source,transition)
    if sorted(set(frame.trade_date.dt.strftime('%Y-%m-%d')))!=cal:
        raise ValueError('market_denominator_calendar_disagreement')
    codes = proven_symbols(reader,proofs,prev,period,sources) if prev and proofs else set()
    previous = None
    with duckdb.connect(config={'threads':2}) as con:
        if codes:
            previous = con.execute('''select distinct security_id,stock_code,post_chain from
                read_parquet(?,hive_partitioning=false)''',[str(reader.file(built[prev]['inputs']))]).fetchdf()
        assign_chains(frame,period,previous,codes)
        # Keyed temporary objects can survive a crash before the verified receipt. Recreate
        # from the pinned inputs and compare bytes before reusing such an orphan.
        inputs = save_partition(settings,frame,inputs_path)
        files = [str(reader.file(built[m]['inputs'])) for m in history]+[str(inputs_path)]
        days = pd.DatetimeIndex([day for m in [*history,period] for day in calendars[m][0]])
        result = rolling_factors(con,files,days,period)
    dates = pd.to_datetime(result.trade_date)
    result['feature_available_at'] = (dates+pd.Timedelta(hours=15,minutes=1)).dt.tz_localize('Asia/Shanghai')
    result['feature_time_verified'] = False
    result['research_ready'] = False
    following = pd.Series(pd.to_datetime(cal[1:]+[next_day]),index=pd.to_datetime(cal))
    result['earliest_decision_at'] = (dates.map(following)+pd.Timedelta(hours=9,minutes=30)).dt.tz_localize('Asia/Shanghai')
    if len(result)!=len(frame) or result.duplicated(['security_id','trade_date']).any():
        raise ValueError('market_rolling_changed_denominator')
    summary, daily = coverage(result,period)
    data = save_partition(settings,result,objects/(key+'.parquet'))
    quality = write_object(settings,folder/'quality',daily)
    receipt = dict(source_key=key, source=source,inputs=inputs,data=data,quality=quality,
                   period=period,calendar=cal,summary=summary,rows=len(result),eligible=int(result.entry_candidate.sum()),
                   proofs=proofs,previous_inputs=dependencies['previous_inputs'],source_kind='early' if period<'2021-01' else 'frozen')
    ref = write_object(settings,folder/'receipts',receipt)
    receipt_path.parent.mkdir(parents=True,exist_ok=True)
    json_new(receipt_path,ref)
    print('Published market month',period,len(result),'rows',flush=True)
    return receipt


def save_partition(settings, frame, path):
    if path.exists():
        with NamedTemporaryFile(suffix='.parquet',dir=path.parent,delete=False) as tmp:
            comparison = Path(tmp.name)
        comparison.unlink()
        try:
            parquet_new(frame,comparison)
            if sha256(comparison)!=sha256(path):
                raise ValueError('market_partition_orphan_mismatch')
        finally:
            comparison.unlink(missing_ok=True)
    else:
        parquet_new(frame,path)
    return file_reference(settings,path)


def sync_market(settings):
    folder = settings.reports/KIND
    with exclusive_file_lock(folder/'writer.lock',timeout=180):
        reader = PublicationReader(settings)
        sources, edges, transition, refs = history_sources(reader)
        implementation = producer()
        if implementation!=LOADED_PRODUCER:
            raise RuntimeError('restart_market_factor_producer_after_code_change')
        current_ref, current = current_market(settings)
        if current and current['sources']==refs and current['implementation']==implementation:
            return current_ref
        if current and set(current['core_months'])-set(sources):
            raise ValueError('market_source_checkpoint_regression')
        if current and any(current['sources'].get(key) and current['sources'][key]!=refs.get(key)
                           for key in ('warmup','warmup_seam')):
            raise ValueError('early_warmup_source_checkpoint_regression')
        previous_registry = current and current['sources'].get('market_seams')
        if previous_registry and previous_registry!=refs.get('market_seams'):
            previous = reader.json(previous_registry)['seams']
            additions = reader.json(refs['market_seams'])['seams'] if refs.get('market_seams') else {}
            if any(additions.get(pair)!=ref for pair,ref in previous.items()):
                raise ValueError('已验收的行情接缝缺失或被替换')
        calendars = {period:calendar_for(reader,period,source) for period,source in sorted(sources.items())}
        months = {}
        for period in sorted(sources):
            prev = str(pd.Period(period,freq='M')-1)
            proofs = sorted(edges.get(prev+':'+period,[]),key=lambda r:r['sha256'])
            months[period] = publish_month(reader,folder,period,sources,proofs,transition,
                                           implementation,calendars,months)
        expected = pd.period_range('2012-01','2026-10',freq='M').astype(str).tolist()
        context = {WARMUP_PERIOD:months.pop(WARMUP_PERIOD)} if WARMUP_PERIOD in months else {}
        if not set(months).issubset(expected) or not months:
            raise ValueError('market_release_outside_registered_scope')
        body = dict(kind=KIND,implementation=implementation,sources=refs,periods=expected,core_months=sorted(months),
                    months=months,factors=list(FACTORS),transition=transition,research_ready=False,
                    timing='after close 15:01 Asia/Shanghai assumed, earliest decision next exchange session 09:30')
        if context:
            body['context_months'] = context
        released = write_object(settings,folder/'releases',body)
        update_pointer(folder/'current.json',released)
        return released
