"""Run the locked, common-pool comparisons using the workbench training and account engines."""
import json
from itertools import count
import os
import subprocess
import sys

import pandas as pd
from .infra.parquet import read_pinned_parquet

from .factor_mining import TARGET, frozen_json, release, state_dir
from .config import PROJECT_ROOT
from .lab_runner import run_job
from .lab_spec import BASE_FEE, defaults
from .lab_store import LabStore, active_process, digest
from .locking import exclusive_file_lock
from .market_formula_store import _replace
from .infra.artifacts import file_reference
from .mining_stats import clean_table
from .infra.publication import PublicationReader
from .selection_experiment import paired_net_returns


def specs(rec):
    groups={}
    for f in rec['admitted']:
        row=rec['factors'][f]
        groups.setdefault(row['horizon'],[]).append(f)
    for h,names in sorted(groups.items()):
        names.sort(key=lambda f:(-min(rec['factors'][f]['screen'][k] for k in ('ic','rank_ic')),f))
        methods=(('SingleFactor','最佳单因子'),)
        if len(names)>1:
            methods+=(('EqualRank','因子排名等权'),('XGBoost','XGBoost'))
        for method,label in methods:
            title=f'{h} 日 · {label}'
            yield h,method,defaults(fees=BASE_FEE)|dict(name=title,model_name=title,mode='train',algorithm=method,
                factors=names.copy(),feature_transform='raw',target_transform='rank',candidate_policy='complete_factors',
                horizon=h,hold=h,interval=h+1,phase=-1,sweep='positions',values=[4,30],positions=4,
                initial_cash=1000000.,incomplete_cycle_policy='continuous')


def ensure_job(store,spec,ref,study):
    old=None
    for attempt in count():
        token=digest([ref,spec['horizon'],spec['algorithm'],attempt])[:32]
        key,new=store.register(spec,token,study=study,parent=old,mining_release=ref)
        row=store.get(key)
        if new or row['state']=='queued':
            print('启动 '+spec['name']+' '+key,flush=True)
            run_job(store.settings,key)
            return key
        if row['state']=='complete':
            store.result(key)
            return key
        if row['state']=='running' and active_process(row.get('pid')):
            raise RuntimeError('此组已有运行中的任务 '+key)
        if row['state']=='running':
            store.set_state(key,'failed','原工作进程已退出；保留未发布的尝试')
        old=key
        if study is None:
            study=next(r['study_id'] for r in store.list() if r['id']==key)


def verify_pool(reader,left,right):
    if left['parts'].keys()!=right['parts'].keys():
        raise ValueError('同池预测月份不同')
    cols=['trade_date','security_id','stock_code','stage']
    total=0
    for m in sorted(left['parts']):
        def keys(pred):
            data=pd.concat([read_pinned_parquet(reader.file(r),columns=cols) for r in pred['parts'][m]],ignore_index=True)
            if data.duplicated(cols[:3]).any():
                raise ValueError('重复预测')
            return data.sort_values(cols,ignore_index=True)
        a,b=keys(left),keys(right)
        pd.testing.assert_frame_equal(a,b,check_dtype=False)
        total+=len(a)
    return total


def compare(settings):
    """Start training with fresh research imports after the long screening process."""
    subprocess.run([sys.executable,'-u','-B',str(PROJECT_ROOT/'scripts/factor_mining.py'),'compare','--write'],
                   cwd=PROJECT_ROOT,check=True,env=os.environ|{'QUANT_CONFIG':str(settings.config_path),
                   'QUANT_DATA_ROOT':str(settings.data_root)},creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))


def run_comparison(settings):
    ref,rec=release(settings)
    if len(rec.get('admitted',[]))<TARGET:
        raise ValueError(f'新增单因子尚未达到 {TARGET} 项')
    folder=settings.reports/'factor_mining_v1'/rec['study']
    path=folder/'comparison.json'
    with exclusive_file_lock(state_dir(settings)/'comparison.lock',timeout=1):
        if path.is_file():
            return json.loads(path.read_bytes())
        store=LabStore(settings)
        reader=PublicationReader(settings)
        jobs={}
        study=None
        sources={}
        navs={}
        rows=[]
        for h,method,spec in specs(rec):
            key=ensure_job(store,spec,ref,study)
            if study is None:
                study=next(r['study_id'] for r in store.list() if r['id']==key)
                store.rename_study(study,'自动因子挖掘 · 同期限对照')
            record=store.result(key)
            if record['sources']['factor_mining']['release']!=ref or len(record['results'])!=2:
                raise ValueError('比较版本或账户数不同')
            jobs.setdefault(h,{})[method]=dict(run=key,release=store.get(key)['published'])
            first=record['results'][0]['prediction']
            if h in sources:
                jobs[h][method]['same_pool_rows']=verify_pool(reader,sources[h],first)
            else:
                sources[h]=first
            for item in record['results']:
                if item['prediction']['id']!=first['id']:
                    raise ValueError('同一模型的持仓数组别未复用同一预测')
                k=item['spec']['positions']
                account=item['account']
                files=account['outputs']
                metrics=read_pinned_parquet(reader.file(files['phase_metrics']))
                nav=read_pinned_parquet(reader.file(files['nav']),columns=['date','phase','equity'])
                nav.attrs['initial_cash']=spec['initial_cash']
                navs.setdefault((h,k),{})[method]=nav
                orders=read_pinned_parquet(reader.file(files['orders']),columns=['status'])
                comp=dict(horizon=h,algorithm=method,positions=k,phases=len(metrics),days=nav.date.nunique(),
                    median_return=float(metrics.total_return.median()),median_costs=float(metrics.costs.median()),
                    orders=orders.status.value_counts().to_dict(),run=key)
                evaluation=read_pinned_parquet(reader.file(first['evaluation']))
                comp['evaluation']=clean_table(evaluation.groupby('stage',as_index=False).agg(
                    ic=('ic','mean'),rank_ic=('rank_ic','mean'),days=('rank_ic','count'),pairs=('pairs','sum')))
                rows.append(comp)
            _replace(folder/'comparison_progress.json',dict(study=study,jobs={str(k):v for k,v in jobs.items()},rows=rows))
        paired=[]
        for (h,k),nav in navs.items():
            pairs=[(m,'SingleFactor') for m in nav if m!='SingleFactor']
            paired.extend(dict(horizon=h,positions=k,**result) for result in paired_net_returns(nav,dict(
                primary_pairs=pairs,repeats=1000,seed=20261122,block_lengths=[21,42])))
        result=dict(kind='factor_mining_comparison_v1',source=ref,study=study,jobs={str(k):v for k,v in jobs.items()},
                    accounts=rows,paired=paired)
        frozen_json(path,result)
        _replace(state_dir(settings)/'comparison.json',file_reference(settings,path))
        print('同池账户比较已发布 '+str(path),flush=True)
        return result
