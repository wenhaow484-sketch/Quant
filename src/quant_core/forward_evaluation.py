"""Append mature open-to-open quote evaluations against the original recorded population."""
from uuid import uuid4

import duckdb
import numpy as np
import pandas as pd

from .experiment_samples import KEYS
from .forward_campaign import campaign_root,close_available,registered
from .forward_inputs import ReceiptSource,get_pool,observations,price_requests,state_requests
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .post_open_core import consistent_same_bar_adjustment
from .prediction_archive import actual_now,append_evaluation,aware,verify_archive
from .infra.publication import PublicationReader
from .reference_quality import check_keys,read_raw
from .research_cache import calendar_from_cache


def price_frame(provider,reader,days,symbols,method):
    # 故意用不同的查询区间独立复核两端报价，收益主值来自同一跨期请求。
    fields=['open','high','low','close']
    requests=[(method,params) for _,params in price_requests(days,symbols,ohlc=True)]
    records=provider.fetch(requests)
    parts=observations(reader,records,requests,{method:fields})
    size=min(1000,20000//len(days))
    primary=pd.concat([f for _,f in parts[:(len(symbols)+size-1)//size]],ignore_index=True)
    keys=['stock_code','trade_date']
    check_keys(primary,keys)
    if len(requests)>(len(symbols)+size-1)//size:
        small=parts[-1][1].set_index(keys)[fields].sort_index()
        larger=primary.loc[primary.stock_code.isin(requests[-1][1]['symbol'])].set_index(keys)[fields].sort_index()
        pd.testing.assert_frame_equal(small,larger,check_dtype=False,check_exact=True)
    return primary.set_index(keys)[fields].apply(pd.to_numeric,errors='raise')


def mature_quotes(settings,reader,provider,record,days):
    with duckdb.connect() as con:
        scores=con.read_parquet(str(reader.file(record['outputs']['rows']))).project(','.join(KEYS)).df()
    symbols=sorted(scores.stock_code)
    pool=get_pool(reader,days,provider.fetch(state_requests(days))).set_index(['stock_code','trade_date'])
    complete=pool.groupby(level='stock_code').size().reindex(symbols).eq(len(days))
    quotes=price_frame(provider,reader,days,symbols,'get_stock_daily_post')
    valid=complete.copy()
    endpoints=[]
    for day in days[[0,-1]]:
        single=pd.DatetimeIndex([day])
        post=price_frame(provider,reader,single,symbols,'get_stock_daily_post')
        ordinary=price_frame(provider,reader,single,symbols,'get_stock_daily')
        keys=pd.MultiIndex.from_product([symbols,single],names=quotes.index.names)
        main=quotes.reindex(keys).to_numpy(float)
        independent=post.reindex(keys).to_numpy(float)
        plain=ordinary.reindex(keys).to_numpy(float)
        usable=(np.isfinite(main)&np.isfinite(independent)&np.isfinite(plain)&(main>0)&(plain>0)).all(axis=1)
        good=usable.copy()
        if usable.any():
            good[usable] &= np.isclose(main[usable],independent[usable],rtol=1e-9,atol=0).all(axis=1)
            good[usable] &= consistent_same_bar_adjustment(main[usable],plain[usable])
        tradable=pool.reindex(keys).is_suspended.eq(False).fillna(False).to_numpy(bool)
        valid &= good & tradable
        endpoints.append(pd.Series(main[:,0],index=symbols))
    value=(endpoints[1]/endpoints[0]-1).where(valid)
    label=record['target']
    result=scores.copy()
    result[label['name']]=result.stock_code.map(value)
    result[label['valid']]=result[label['name']].notna()
    # 日线的成熟时间同时受退出日收盘、真实取回时间约束。
    result[label['maturity']]=aware(actual_now())
    return result


def evaluate_due(settings):
    reader=PublicationReader(settings)
    deployment,plan,calendar=registered(settings,reader)
    now=aware(actual_now())
    entries=verify_archive(settings)
    evaluated=[e['record']['prediction_event'] for e in entries if e['record']['kind']=='prediction_evaluation_v1']
    pending=[e for e in entries if e['record'].get('deployment')==deployment and e['reference'] not in evaluated]
    if not pending:
        return []
    emitted=[]
    with exclusive_file_lock(campaign_root(settings)/'evaluation.lock'),ReceiptSource(settings) as provider:
        if now.year>calendar[-1].year:
            for year in range(calendar[-1].year+1,now.year+1):
                params=dict(start_date=f'{year}0101',end_date=f'{year}1231',exchange='SH')
                ref=provider.fetch([('get_trade_cal',params)])[0]
                raw,meta=read_raw(reader,ref)
                later=calendar_from_cache([(raw,meta|{'evidence_id':meta['batch_id']})],required_range=(params['start_date'],params['end_date']))
                calendar=calendar.append(later)
        for item in pending:
            record=item['record']
            entry=aware(record['planned_decision_at']).tz_convert('Asia/Shanghai').tz_localize(None).normalize()
            i=calendar.get_loc(entry)
            if i+20>=len(calendar) or now<close_available(calendar[i+20]):
                continue
            fresh=verify_archive(settings)
            if any(e['record'].get('prediction_event')==item['reference'] for e in fresh):
                continue
            labels=mature_quotes(settings,reader,provider,record,calendar[i:i+21])
            folder=campaign_root(settings)/'labels'/uuid4().hex
            folder.mkdir(parents=True)
            parquet_new(labels,folder/'labels.parquet')
            ref=file_reference(settings,folder/'labels.parquet')
            evidence=dict(prediction=item['reference'],deployment=deployment,labels=ref,
                          sources=list(reader.inputs.values()),exit_date=str(calendar[i+20].date()))
            json_new(folder/'evidence.json',evidence)
            emitted.append(append_evaluation(settings,item['reference'],ref,
                        evidence=[file_reference(settings,folder/'evidence.json'),*evidence['sources']]))
    return emitted
