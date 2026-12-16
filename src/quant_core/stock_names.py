"""Latest verified short names. This publication is used only when rendering a security code."""
from collections import defaultdict
from functools import lru_cache
import json
import re

import duckdb
import pandas as pd

from .config import PROJECT_ROOT
from .locking import exclusive_file_lock
from .infra.hashing import sha256
from .infra.publication import update_pointer, write_object
from .infra.publication import PublicationReader
from .research_dataset import is_shsz_ashare


KIND = 'stock_name_notes_v1'
CODE = re.compile(r'[0-9]{6}\.(?:SH|SZ|BJ)')


def annotate(code, names):
    if not isinstance(code,str) or not CODE.fullmatch(code):
        return code
    return f'{code}（{names.get(code) or "简称待核"}）'


@lru_cache(maxsize=4)
def _cached(settings, pointer):
    value = PublicationReader(settings).json(json.loads(pointer))
    if value['kind']!=KIND or not isinstance(value['names'],dict):
        raise ValueError('简称索引类型无效')
    return value['names']


def names_for_display(settings):
    pointer = settings.reports/KIND/'current.json'
    try:
        return _cached(settings,pointer.read_bytes())
    except (OSError,ValueError,KeyError):
        # Keep raw codes readable if the optional display evidence is unavailable.
        return {}


def _observe(observations, code, day, name):
    if not is_shsz_ashare(code) or not isinstance(name,str) or not name.strip():
        return
    row = observations.get(code)
    if row is None or day > row[0]:
        observations[code] = [day,[name.strip()]]
    elif day == row[0] and name.strip() not in row[1]:
        row[1].append(name.strip())
        row[1].sort()


def _raw_names(reader, receipt, observations, *, day=None, wanted=None, first=None, last=None):
    meta = reader.json(dict(path=receipt['manifest_path'],sha256=receipt['manifest_sha256']))
    if meta['method'] not in ('get_stock_daily','get_stock_detail') or 'name' not in meta['frame']['columns']:
        return
    if wanted is not None and not wanted.intersection(meta['params'].get('symbol',[])):
        return
    file = reader.file(dict(path=meta['parquet_path'],sha256=meta['parquet_sha256']))
    cols = ['symbol','name'] + ([] if day else ['date'])
    projection = ','.join('"' + c + '"' for c in cols)
    with duckdb.connect() as con:
        frame = con.execute(f'SELECT {projection} FROM read_parquet(?, hive_partitioning=false)', [str(file)]).df()
    if wanted is not None:
        frame = frame.loc[frame.symbol.isin(wanted)]
    frame = frame.loc[frame.name.notna() & frame.name.astype(str).str.strip().ne('')].copy()
    frame['day'] = day or ''  # detail snapshots carry one signed observation date
    if not day:
        frame['day'] = pd.to_datetime(frame.date.astype(str),format='mixed').dt.strftime('%Y-%m-%d')
        frame = frame.loc[frame.day.between(first,last)]
        frame = frame.loc[frame.day.eq(frame.groupby('symbol').day.transform('max'))]
    for code,stamp,name in frame[['symbol','day','name']].drop_duplicates().itertuples(index=False,name=None):
        _observe(observations,code,stamp,name)


def _historical(reader, baseline):
    market = reader.json(baseline)
    identities = defaultdict(set)
    months = defaultdict(set)
    with duckdb.connect(config={'threads':2}) as con:
        for month,part in sorted(market['months'].items(),reverse=True):
            rows = con.execute('select stock_code,security_id,bool_and(identity_warning is false) '
                               'from read_parquet(?,hive_partitioning=false) group by all',
                               [str(reader.file(part['data']))]).fetchall()
            for code,sid,verified in rows:
                if code not in identities:
                    months[month].add(code)
                identities[code].add(sid if verified else None)
    ids = {code:next(iter(values)) if len(values)==1 and None not in values else None
           for code,values in identities.items()}
    observations = {}
    metadata = json.loads((PROJECT_ROOT/'config/financial_exploration_release_v1.json').read_bytes())['metadata']
    for result in reader.json(metadata)['results']:
        task = result['task']
        if result['status']=='OK' and task['method']=='get_stock_detail':
            _raw_names(reader,result['record'],observations,day=pd.Timestamp(task['params']['date']).date().isoformat())
    pending = set()
    for month in sorted(market['months'],reverse=True):
        part = market['months'][month]
        wanted = {code for code in months[month] | pending
                  if code not in observations or observations[code][0] < part['calendar'][-1]}
        if wanted:
            source = reader.json(part['source']['base_core']['quality'])
            for rec in source['inputs']:
                if rec['method']=='get_stock_daily':
                    _raw_names(reader,rec,observations,wanted=wanted,first=part['calendar'][0],last=part['calendar'][-1])
        pending = {code for code in wanted if code not in observations or observations[code][0] < part['calendar'][0]}
    return ids,observations,metadata


def _resolve(ids, observations):
    by_id = {}
    for code,(day,options) in observations.items():
        sid = ids.get(code)
        if sid:
            prev = by_id.get(sid)
            if prev is None or day>prev[0]:
                by_id[sid] = (day,set(options))
            elif day==prev[0]:
                prev[1].update(options)
    names = {}
    for code,sid in ids.items():
        choices = by_id.get(sid,(None,set()))[1]
        names[code] = next(iter(choices)) if len(choices)==1 else None
    return names


def publish_names(settings):
    folder = settings.reports/KIND
    reader = PublicationReader(settings)
    with exclusive_file_lock(folder/'publish.lock',timeout=10):
        from .closing_update import latest
        # Another updater can publish between signal generation and this lock.
        close = latest(settings)
        if close is None:
            raise ValueError('简称缺少盘后行情发布')
        producer = sha256(__file__)
        pointer = folder/'current.json'
        old = reader.json(json.loads(pointer.read_bytes())) if pointer.exists() else {}
        if old.get('closing') == close['release'] and old.get('producer') == producer:
            return old
        if old.get('baseline') == close['baseline'] and old.get('producer') == producer:
            ids,obs,metadata = old['identities'],old['observations'],old['metadata']
            prior = old['sources']
        else:
            ids,obs,metadata = _historical(reader,close['baseline'])
            prior = {}
        sources = {d:e['source'] for d,e in close['days'].items()}
        changed = sorted(d for d in sources if sources[d]!=prior.get(d))
        # A corrected earlier receipt can remove a formerly valid name. Rebuild the
        # display publication if a previously consumed day changed.
        if set(prior)-sources.keys() or any(d in prior for d in changed):
            ids,obs,metadata = _historical(reader,close['baseline'])
            changed = sorted(sources)
        for d in changed:
            entry = close['days'][d]
            with duckdb.connect() as con:
                rows = con.execute(
                    'SELECT stock_code, identity_warning FROM read_parquet(?, hive_partitioning=false)',
                    [str(reader.file(entry['data']))],
                ).df()
            codes = set(rows.stock_code)
            for code,warning in rows.itertuples(index=False,name=None):
                if pd.isna(warning) or warning:
                    ids[code] = None
                else:
                    ids.setdefault(code,code)
            for rec in reader.json(sources[d])['quotes']['raw_receipts']:
                if rec['method']=='get_stock_daily':
                    _raw_names(reader,rec,obs,wanted=codes,first=d,last=d)
        names = _resolve(ids,obs)
        value = dict(kind=KIND,as_of=close['as_of'],closing=close['release'],baseline=close['baseline'],producer=producer,
                     metadata=metadata,identities=ids,observations=obs,sources=sources,names=names)
        update_pointer(pointer,write_object(settings,folder/'releases',value))
        return value
