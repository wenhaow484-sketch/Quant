"""按报告期与证券复用三表全版本回执，严格区分公告日与实际接收时间。"""
from collections import Counter
from itertools import batched
from uuid import uuid4

import numpy as np
import pandas as pd

from .bulk_month import fingerprint
from .financial_collection import multiset, normalized, report_task
from .financial_fields import KEYS, NATIVE
from .lake import json_new, parquet_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .reference_data import collect
from .reference_quality import read_raw


FIELDS=('parent_profit','parent_equity','net_profit','operating_cashflow','total_assets','total_liabilities','total_equity')
NAMES=[NATIVE[k] for k in FIELDS]
CUTOFF='2020-12-31'


def quarters_for(period, stop):
    q=pd.Period(period,freq='Q')
    last=q if q.end_time.normalize()<=pd.Timestamp(stop) else q-1
    # 最长 250 日的主报告期及其上年同期底稿。
    return [str(k).lower() for k in pd.period_range(q-7,last,freq='Q')]


def archive_ranges(quarters):
    return sorted({(f'{q.start_time.year//2*2}q1',f'{min(2020,q.start_time.year//2*2+1)}q4')
                   for q in pd.PeriodIndex(quarters,freq='Q')})


def validated_rows(reader, task, item):
    if item['task']!=task or item['status'] not in ('OK','EMPTY'):
        raise ValueError('financial_request_incomplete_'+item.get('category','scope'))
    raw,meta=read_raw(reader,item['record'])
    if (meta['method']!=task['method'] or meta['params']!=task['params']
            or meta['batch_id']!=item['record']['batch_id'] or meta['fetched_at']!=item['fetched_at']
            or len(raw)!=item['rows'] or meta['empty_response']!=raw.empty):
        raise ValueError('early_financial_raw_receipt_mismatch')
    return raw,meta


def lookup(reader, folder, start, end):
    known={}
    for path in sorted(folder.glob('*/batch.json')):
        ref=file_reference(reader.settings,path)
        batch=reader.json(ref)
        if (batch['range']!=[start,end] or batch['cutoff']!=CUTOFF or batch['fields']!=list(FIELDS)
                or fingerprint(batch['plan'])!=path.parent.name or batch['plan']['codes']!=batch['codes']):
            raise ValueError('early_statement_archive_scope_mismatch')
        for code in batch['codes']:
            if code in known:
                raise ValueError('duplicate_early_statement_archive_coverage')
            known[code]=ref
    return known


def build_archive(settings,reader,codes,start,end,folder):
    codes=sorted(codes)
    request_plan=dict(codes=codes,range=[start,end],fields=list(FIELDS),cutoff=CUTOFF)
    out=folder/fingerprint(request_plan)
    out.mkdir(parents=True,exist_ok=True)
    tasks=[]
    for i,chunk in enumerate(batched(codes,72)):
        tasks.append(report_task(f'detail_{i}',chunk,start,end,CUTOFF,fields=KEYS+NAMES))
        for side in (0,1):
            if chunk[side::2]:
                tasks.append(report_task(f'keys_{i}_{side}',chunk[side::2],start,end,CUTOFF,fields=KEYS))
        if len(chunk)>1:
            tasks.append(report_task(f'amounts_{i}',chunk[::max(2,len(chunk)//4)],start,end,CUTOFF,fields=KEYS+NAMES))
    collection=collect(settings,tasks,progress=lambda _:None)
    collection_ref=file_reference(settings,collection)
    report=reader.json(collection_ref)
    if report['plan_sha256']!=sha256(collection.with_name('request_plan.json')):
        raise ValueError('early_financial_request_plan_changed')
    rows,partials,detail,amounts,empty=[],{}, {},{},0
    for task,item in zip(tasks,report['results'],strict=True):
        raw,meta=validated_rows(reader,task,item)
        value=normalized(raw,task)
        name,group,*_=task['id'].split('_')
        if name=='keys':
            partials.setdefault(group,Counter()).update(multiset(value,KEYS))
        elif name=='amounts':
            if amounts[group]!=multiset(value,KEYS+NAMES):
                raise ValueError('early_statement_amount_crosscheck_failed')
        else:
            detail[group]=multiset(value,KEYS)
            chunk=task['params']['symbol']
            sample=set(chunk[::max(2,len(chunk)//4)])
            amounts[group]=multiset(value[value.symbol.isin(sample)],KEYS+NAMES)
            empty+=value.empty
            std=value.rename(columns={'symbol':'stock_code','quarter':'report_period','date':'announced_on',
                                      **dict(zip(NAMES,FIELDS))}).copy()
            std['announced_on']=pd.to_datetime(std.announced_on,format='%Y%m%d')
            for field in FIELDS:
                std[field]=pd.to_numeric(std[field],errors='raise').astype(float)
                if np.isinf(std[field]).any():
                    raise ValueError('early_statement_nonfinite_amount')
            std['raw_batch_id']=meta['batch_id']
            std['retrieved_at']=pd.Timestamp(meta['fetched_at'])
            std['raw_ordinal']=range(len(std))
            rows.append(std)
    if partials!=detail:
        raise ValueError('early_statement_split_versions_mismatch')
    frame=pd.concat(rows,ignore_index=True)
    path=out/(uuid4().hex+'.parquet')
    parquet_new(frame,path)
    batch=dict(kind='early_statement_archive_v2',plan=request_plan,**request_plan,rows=len(frame),
               requests=len(tasks),empty_detail_batches=int(empty),collection=collection_ref,
               data=file_reference(settings,path),actual_collected_at=report['completed_at'])
    json_new(out/'batch.json',batch)
    return file_reference(settings,out/'batch.json')


def archives(settings,reader,codes,known_strict,quarters,first_strict):
    refs=[]
    for start,end in archive_ranges(quarters):
        needed=set(codes)-(set(known_strict) if start>=first_strict else set())
        if not needed:
            continue
        folder=settings.reports/'early_statement_archive_v2'/f'{start}_{end}'
        with exclusive_file_lock(folder/'write.lock'):
            known=lookup(reader,folder,start,end)
            missing=sorted(needed-set(known))
            if missing:
                ref=build_archive(settings,reader,missing,start,end,folder)
                known.update(dict.fromkeys(missing,ref))
            refs.extend({known[code]['sha256']:known[code] for code in sorted(needed)}.values())
    return refs
