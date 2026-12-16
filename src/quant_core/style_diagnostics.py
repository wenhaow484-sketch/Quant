"""冻结预测时钟后的单因子报价与训练段横截面相关性。"""
from itertools import combinations
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from .infra.hashing import fingerprint
from .csmar_diagnostic_inputs import DiagnosticInputs
from .csmar_financial import read
from .csmar_indicator_history import POLICY as CANDIDATES, checkpoint
from .csmar_indicator_study import frozen_month, summaries
from .factor_diagnostics import evaluate_factor_day
from .factor_registry import FACTOR_IDS
from .infra.artifacts import json_new, utc_now
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .published_experiments import research_sources
from .style_finance import NAMESPACE, PROTOCOL
from .style_panel import FEATURES, PINS


def correlations(pool, features, minimum):
    mask=pool[features].notna().to_numpy(dtype=np.int32)
    n=mask.T@mask
    matrix=pool[features].corr(method='spearman',min_periods=minimum).to_numpy()
    return [(a,b,int(n[i,j]),matrix[i,j]) for (i,a),(j,b) in combinations(enumerate(features),2)
            if a in FEATURES or b in FEATURES]


def daily_scores(group, day, policy, stage):
    data, tiers=[],[]
    profitability=['roa_ttm','parent_roe_ttm']
    groups=[('own',group,FEATURES),('common_7_and_roa',group.dropna(subset=list(FEATURES)),FEATURES),
            ('profitability_common',group.dropna(subset=profitability),profitability)]
    # 只投影报价所需列。分层含未成熟标签的候选，观测标签仅在报价计算使用。
    for scope,frame,cols in groups:
        for field in cols:
            view=frame[['trade_date','observed','label_open_post_20',field]]
            row,layers=evaluate_factor_day(view,field,policy['groups'],policy['min_pairs'],trade_date=day)
            pairs=view.loc[view.observed & view[field].notna()]
            row['ic']=pairs[field].corr(pairs.label_open_post_20) if pd.notna(row['rank_ic']) else None
            row.update(scope=scope,stage=stage,immature=int((frame[field].notna() & frame.sample_reason.isin(
                       ['immature_at_cutoff','not_mature_at_actual_evaluation'])).sum()))
            data.append(row)
            tiers.extend(dict(x,stage=stage,scope=scope) for x in layers)
    return data,tiers


def one_month(study,m,panel,policy,at,out):
    with duckdb.connect(config={'threads':2,'memory_limit':'1GB'}) as con:
        con.execute("SET TimeZone='Asia/Shanghai'")
        frame=frozen_month(con,study,study.calendar,study.marts[m],study.extras[m],str(panel),list(FEATURES))
    frame['observed'] &= frame.label_open_post_available_at_20.le(pd.Timestamp(at))
    frame.loc[~frame.observed & frame.sample_reason.eq('supervised'),'sample_reason']='not_mature_at_actual_evaluation'
    corr,stats,tiers=[],[],[]
    columns=list(FEATURES)+list(FACTOR_IDS)
    for (stage,day),g in frame.groupby(['stage','trade_date'],sort=True):
        pool=g.loc[g.scorable]
        if stage=='train' or stage in policy['diagnostic_stages']:
            # 训练相关性没有标签筛选；验证段只报描述性量价关系。
            for left,right,n,value in correlations(pool,columns,policy['min_pairs']):
                if stage=='train' or right in FACTOR_IDS:
                    corr.append((stage,day,left,right,n,value))
        if stage in policy['diagnostic_stages']:
            d,t=daily_scores(pool,day,policy,stage)
            stats.extend(d)
            tiers.extend(t)
    files={}
    for name,frame in [('daily',pd.DataFrame(stats)),('tiers',pd.DataFrame(tiers)),('correlations',
                      pd.DataFrame(corr,columns=['stage','trade_date','lhs','rhs','pairs','spearman']))]:
        if len(frame):
            files[name]=out/(name+'.parquet')
            parquet_new(frame,files[name])
    return files,dict()


def diagnose(settings):
    pins=read(PINS)
    policy=read(CANDIDATES)['evaluation']
    study=DiagnosticInputs(settings,research_sources()['price_volume_v1']['comparison'])
    r=study.reader
    panel=r.json(pins['panel'])
    deps=dict(panel=pins['panel'],source=study.sources,protocol=sha256(PROTOCOL),
              implementation={n:sha256(Path(__file__).with_name(n+'.py')) for n in
                              ('style_diagnostics','csmar_indicator_study','factor_diagnostics','csmar_diagnostic_inputs')})
    root=settings.reports/NAMESPACE/'diagnostics'/fingerprint(deps)
    with exclusive_file_lock(settings.state/'style-diagnostics-v1.lock'):
        root.mkdir(parents=True,exist_ok=True)
        clock=root/'clock.json'
        if not clock.exists():
            json_new(clock,dict(evaluated_at=utc_now(),dependencies=deps))
        at=read(clock)['evaluated_at']
        parts={}
        paths={'daily':[],'tiers':[],'correlations':[]}
        for m,ref in panel['months'].items():
            folder=root/'months'/m
            raw=r.file(r.json(ref)['outputs']['raw_characteristics'])
            part=checkpoint(settings,r,folder,dict(run=fingerprint(deps),month=ref,as_of=at),
                            lambda out:one_month(study,m,raw,policy,at,out))
            parts[m]=file_reference(settings,folder/'manifest.json')
            for k,ptr in part['outputs'].items():
                paths[k].append(str(r.file(ptr)))
            if m.endswith('-01'):
                print('diagnostic',m,flush=True)
        def finish(out):
            with duckdb.connect() as con:
                daily=con.read_parquet(paths['daily']).df()
                summary=summaries(daily,policy['uncertainty'])
                outputs={'summary':out/'summary.parquet','correlations':out/'correlations.parquet','tiers':out/'tiers.parquet'}
                parquet_new(summary,outputs['summary'])
                con.read_parquet(paths['correlations']).create_view('pairs')
                con.execute("""COPY (SELECT stage,lhs,rhs,count(*) AS days,count(spearman) AS valid_days,
                    sum(pairs) AS pair_n,median(pairs) median_daily_n,avg(spearman) mean_spearman FROM pairs
                    GROUP BY ALL ORDER BY stage,lhs,rhs) TO ? (FORMAT PARQUET)""",[str(outputs['correlations'])])
                con.read_parquet(paths['tiers']).create_view('tiers')
                con.execute("""COPY (SELECT stage,year(trade_date) AS year,scope,factor_id,quantile,
                    sum(selected) AS selected,sum(observed) AS observed,avg(quote_return) AS equal_day_quote
                    FROM tiers GROUP BY ALL ORDER BY ALL) TO ? (FORMAT PARQUET)""",[str(outputs['tiers'])])
            ptr=out/'parts.json'
            json_new(ptr,dict(months=parts,at=at))
            outputs['parts']=ptr
            return outputs,dict(days=int(daily.trade_date.nunique()),diagnostic_stages=policy['diagnostic_stages'])
        checkpoint(settings,r,root,deps,finish)
    return file_reference(settings,root/'manifest.json')
