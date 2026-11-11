"""预先固定的 Size、BP 单因子报价与同日共同样本相关性。"""
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from .bulk_month import fingerprint
from .csmar_diagnostic_inputs import DiagnosticInputs
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .csmar_indicator_study import diagnostic_day, frozen_month, summaries, block_mean
from .lake import json_new, parquet_new, sha256, utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .published_experiments import research_sources
from .style_cap_financial import NAMESPACE
from .style_cap_panel import PINS
from .style_cap_sources import PROTOCOL

FEATURES=['size','bp']


def measure_day(pool,stage,day,policy):
    pair=pool[FEATURES].dropna()
    rho=np.nan
    if len(pair)>=policy['minimum'] and pair.nunique().min()>1:
        ranks=pair.rank(method='average')
        rho=ranks['size'].corr(ranks.bp)
    stat=dict(stage=stage,trade_date=day,pairs=len(pair),correlation=rho,pool=len(pool))
    if stage=='train':
        return stat,[],[]
    daily,tiers=diagnostic_day(pool,FEATURES,policy,day)
    results={(v['factor_id'],v['scope']):v for v in daily}
    for v in daily:
        v['stage']=stage
        if v['factor_valid']<policy['minimum']:
            v.update(ic=np.nan,rank_ic=np.nan,status='fewer_than_100_finite')
    for row in tiers:
        row['stage']=stage
        if results[row['factor_id'],row['scope']]['factor_valid']<policy['minimum']:
            row.update(quote_return=np.nan,status='fewer_than_100_finite')
    return stat,daily,tiers


def diagnostic_month(study,month,panel,policy,at,out):
    with duckdb.connect(config={'threads':2,'memory_limit':'1GB'}) as con:
        con.execute("SET TimeZone='Asia/Shanghai'")
        frame=frozen_month(con,study,study.calendar,study.marts[month],study.extras[month],str(panel),FEATURES)
    frame['observed'] &= frame.label_open_post_available_at_20.le(pd.Timestamp(at))
    frame.loc[~frame.observed & frame.sample_reason.eq('supervised'),'sample_reason']='not_mature_at_actual_evaluation'
    correlations,daily,tiers=[],[],[]
    for (stage,day),group in frame.groupby(['stage','trade_date'],sort=True):
        if stage not in ('train','validation','diagnostic'):
            continue
        c,d,t=measure_day(group.loc[group.scorable],stage,day,policy)
        correlations.append(c)
        daily.extend(d)
        tiers.extend(t)
    files={}
    for name,items in [('correlations',correlations),('daily',daily),('tiers',tiers)]:
        if items:
            files[name]=out/(name+'.parquet')
            parquet_new(pd.DataFrame(items),files[name])
    return files,dict()


def diagnose(settings):
    pins=read(PINS)
    policy=read(PROTOCOL)
    opts=policy['diagnostic']
    study=DiagnosticInputs(settings,research_sources()['price_volume_v1']['comparison'])
    r=study.reader
    panel=r.json(pins['panel'])
    deps=dict(panel=pins['panel'],source=study.sources,protocol=sha256(PROTOCOL),engine=sha256(Path(__file__)),
              methods={n:sha256(Path(__file__).with_name(n+'.py')) for n in ('csmar_indicator_study','factor_diagnostics')})
    root=settings.reports/NAMESPACE/'diagnostics'/fingerprint(deps)
    with exclusive_file_lock(settings.state/'style-cap-diagnostics-v2.lock'):
        root.mkdir(parents=True,exist_ok=True)
        clock=root/'evaluation.json'
        if not clock.exists(): json_new(clock,dict(at=utc_now()))
        at=read(clock)['at']
        parts={}
        by_name={'daily':[],'tiers':[],'correlations':[]}
        params=dict(groups=opts['buckets'],min_pairs=opts['min_pairs'],minimum=policy['standardize_min'])
        for m,ref in panel['months'].items():
            folder=root/'months'/m
            path=r.file(r.json(ref)['outputs']['characteristics'])
            receipt=checkpoint(settings,r,folder,dict(month=ref,run=fingerprint(deps),as_of=at),
                               lambda out:diagnostic_month(study,m,path,params,at,out))
            parts[m]=file_reference(settings,folder/'manifest.json')
            for k,v in receipt['outputs'].items(): by_name[k].append(str(r.file(v)))
        def finish(out):
            files={}
            with duckdb.connect() as con:
                daily=con.read_parquet(by_name['daily']).df()
                summary=summaries(daily,dict(widths=opts['blocks'],replicates=opts['reps'],seed=opts['seed']))
                tiers=con.read_parquet(by_name['tiers']).df()
                quantiles=tiers.groupby(['stage','scope','factor_id','quantile'],as_index=False).agg(
                    quote_return=('quote_return','mean'),valid_days=('quote_return','count'),observed=('observed','sum'))
                pivot=tiers.pivot(index=['stage','scope','factor_id','trade_date'],columns='quantile',values='quote_return')
                spreads=(pivot[1]-pivot[5]).rename('high_minus_low').reset_index()
                spreads_summary=[]
                for (stage,scope,field),g in spreads.groupby(['stage','scope','factor_id']):
                    v=g.sort_values('trade_date').high_minus_low
                    row=dict(stage=stage,scope=scope,feature=field,days=int(v.count()),mean=v.mean())
                    for width in opts['blocks']:
                        row['low_'+str(width)],row['high_'+str(width)]=block_mean(v,width,opts['reps'],opts['seed'])
                    spreads_summary.append(row)
                pair=con.read_parquet(by_name['correlations']).df()
                corr=pair.groupby('stage',as_index=False).agg(days=('trade_date','size'),valid_days=('correlation','count'),
                          pairs=('pairs','sum'),median_daily_n=('pairs','median'),mean_spearman=('correlation','mean'))
            for name,frame in [('summary',summary),('quantiles',quantiles),('spreads',pd.DataFrame(spreads_summary)),
                               ('correlations',corr)]:
                files[name]=out/(name+'.parquet')
                parquet_new(frame,files[name])
            files['parts']=out/'parts.json'
            json_new(files['parts'],dict(months=parts,actual_at=at))
            return files,dict(model_runs=0,evaluation_days=int(daily.trade_date.nunique()))
        checkpoint(settings,r,root,deps,finish)
    return file_reference(settings,root/'manifest.json')
