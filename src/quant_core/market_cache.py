"""仅在显式catalog/审计运行内选缓存，引用冻结后按哈希读取，不联网。"""
import json
from pathlib import Path
import re

import duckdb
import pandas as pd

from .bulk_month import read_reference
from .config import within_root
from .lake import Lake
from .infra.hashing import sha256
from .market_period import month_bounds
from .research_cache import calendar_from_cache


def read_evidence(settings,reference):
    if reference.get('kind','lake')=='lake':
        return read_reference(settings,reference)
    if reference['kind']!='legacy':raise ValueError('未知缓存来源格式')
    path=within_root(settings.data_root,reference['path'])
    manifest=within_root(settings.data_root,reference['manifest'])
    if sha256(path)!=reference['sha256'] or sha256(manifest)!=reference['manifest_sha256']:
        raise ValueError('审计缓存或manifest哈希不符')
    saved=json.loads(path.read_text(encoding='utf-8'))
    audit=json.loads(manifest.read_text(encoding='utf-8'))
    relative=path.relative_to(manifest.parent).as_posix()
    if audit['files'].get(relative)!=reference['sha256']:
        raise ValueError('审计清单没有这个缓存版本')
    method,params=saved['call']['method'],saved['call']['params']
    if method!=reference['method'] or params!=reference['params']:
        raise ValueError('审计缓存调用身份不符')
    frame=pd.DataFrame(**saved['frame'])
    return frame,{'method':method,'params':params,'fetched_at':saved['call']['recorded_at'],
        'evidence_id':'legacy:'+reference['sha256'],'evidence_hash':reference['sha256']}


def evidence_id(reference):
    return reference['record']['batch_id'] if reference.get('kind','lake')=='lake' else 'legacy:'+reference['sha256']


def legacy_references(settings,run):
    if not run:return []
    if not re.fullmatch(r'\d{8}_\d{6}_\d{6}',run):raise ValueError('非法既有审计运行')
    folder=within_root(settings.data_root,'reports/pandadata/'+run)
    manifest=folder/'audit_manifest.json'
    audit=json.loads(manifest.read_text(encoding='utf-8'))
    selected={}
    for call in audit['calls']:
        if call['status']!='PASS' or call['method'] not in ('get_trade_cal','get_trade_list'):continue
        path=within_root(folder,'raw/'+call['id']+'.json')
        digest=sha256(path)
        if audit['files'].get(path.relative_to(folder).as_posix())!=digest:
            raise ValueError('审计来源哈希不符')
        selected[digest]={'kind':'legacy','path':path.relative_to(settings.data_root).as_posix(),
            'sha256':digest,'manifest':manifest.relative_to(settings.data_root).as_posix(),
            'manifest_sha256':sha256(manifest),'method':call['method'],'params':call['params']}
    return list(selected.values())


def catalog_references(settings,catalogs):
    result={};reader=Lake(settings)
    for relative in catalogs:
        path=within_root(settings.warehouse,relative)
        if not path.is_file():raise ValueError('显式catalog不存在')
        with duckdb.connect(str(path),read_only=True) as con:
            rows=con.execute('SELECT * FROM raw_batches ORDER BY fetched_at,batch_id').fetchall()
        for row in rows:
            record=reader._record(row)
            meta_path=within_root(settings.warehouse,record['manifest_path'])
            if sha256(meta_path)!=record['manifest_sha256']:raise ValueError('Raw来源清单哈希不符')
            meta=json.loads(meta_path.read_text(encoding='utf-8'))
            result[record['batch_id']]={'kind':'lake','method':meta['method'],'params':meta['params'],
                'record':record,'source_catalog':relative}
    return list(result.values())


def choose_month_caches(settings,period,*,legacy_run=None,catalogs=(),post_open=False):
    references=legacy_references(settings,legacy_run)+catalog_references(settings,catalogs)
    year=period[:4];start,end=month_bounds(period)
    calendars=[];trade=[];prices=[];states={};covered=set()
    for ref in references:
        method,params=ref['method'],ref['params']
        if method=='get_trade_cal' and params.get('exchange','SH')=='SH':
            if (params.get('start_date','').replace('-','')<=start and params.get('end_date','').replace('-','')>=end
                    and params.get('is_trading_day') is None):calendars.append(ref)
        if method=='get_trade_list' and params.get('exchange')=='SH':
            dates=params.get('date',[]);dates=[dates] if isinstance(dates,str) else dates
            dates=[d.replace('-','') for d in dates]
            if dates and all(start<=d<=end for d in dates) and not covered.intersection(dates):
                trade.append(ref);covered.update(dates)
        if (method in ('get_stock_daily','get_stock_daily_post') and ref.get('kind','lake')=='lake' and
                params.get('start_date')==start and params.get('end_date')==end and params.get('symbol') and
                params.get('st') is True and params.get('indicator')=='' and
                params.get('fields')==([] if method=='get_stock_daily' else (['symbol','date','open','close'] if post_open else ['symbol','date','close']))):
            prices.append(ref)
        if (method in ('get_suspended_list','get_st_list') and ref.get('kind','lake')=='lake' and
                params=={'start_date':start,'end_date':end}):states.setdefault(method,ref)
    chosen=None
    for ref in calendars:
        frame,meta=read_evidence(settings,ref)
        calendar_from_cache([(frame,meta|{'evidence_id':evidence_id(ref)})],required_range=(start,end))
        if chosen is None:chosen=ref
        else:
            first=calendar_days(settings,chosen,period)
            if list(first)!=list(calendar_days(settings,ref,period)):
                raise ValueError('不同缓存日历有冲突，必须明确选定版本')
    return {'calendar':chosen,'trade':trade,'prices':prices,'states':list(states.values())}


def calendar_days(settings,reference,period):
    frame,meta=read_evidence(settings,reference)
    return calendar_from_cache([(frame,meta|{'evidence_id':evidence_id(reference)})],required_range=month_bounds(period))


def combined_calendar(settings,references,periods):
    """合并明确年度证据，验证完整自然日及重叠冲突；不按非缺失行情补交易日。"""
    if not references or not periods:raise ValueError('跨年日历缺少明确证据/月份')
    records=[];checks=[]
    for reference in references:
        frame,meta=read_evidence(settings,reference)
        records.append((frame,meta|{'evidence_id':evidence_id(reference)}))
        checks.append(pd.DataFrame({'date':pd.to_datetime(frame.nature_date.astype(str),format='mixed'),
                                    'flag':frame.is_trade.astype(str)}))
    if pd.concat(checks).groupby('date').flag.nunique().gt(1).any():
        raise ValueError('跨年度日历来源存在交易状态冲突，禁止自动选较新版本')
    first,last=min(periods),max(periods)
    return calendar_from_cache(records,required_range=(month_bounds(first)[0],month_bounds(last)[1]))
