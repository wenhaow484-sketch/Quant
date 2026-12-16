"""同一预注册方案的完整对照；日横截面聚合后复用原区块抽样。"""
from pathlib import Path
import tempfile
import time

import duckdb
import numpy as np
import pandas as pd

from .experiment_inputs import json_values, read_experiment
from .frozen_source import implementation_record
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.artifacts import file_reference
from .top4_research import paired_uncertainty
from .top4_portfolio import portfolio_metrics


def compare_experiments(bundle,registration,references,*,peak_memory=lambda:None):
    from .experiment_runner import IMPLEMENTATION_FILES
    started=time.monotonic()
    implementation=implementation_record(IMPLEMENTATION_FILES)
    reports={}
    for ref in references:
        report=read_experiment(bundle.settings,ref,reader=bundle.reader)
        if report['kind']!='price_volume_experiment_v1' or report['plan_hash']!=bundle.plan.plan_hash or report['model_name'] in reports:
            raise ValueError('必须明确选择同一方案且不重复的模型结果')
        report['_reference']=ref
        reports[report['model_name']]=report
    names=[m.name for m in bundle.plan.models]
    if set(reports)!=set(names): raise ValueError('对照须提供方案内全部模型，不能只选表现好的模型')
    base=reports['M0']
    for report in reports.values():
        for key in ('sample_hashes','sample_counts','backtest_dates','backtest_contract','versions'):
            if report[key]!=base[key]: raise ValueError(f'比较样本或规则不可比 {key}')
        if report['implementation']['files_sha256']!=base['implementation']['files_sha256']:
            raise ValueError('四组实验执行源码不同，须先解释/统一重跑')
    def read(con,report,name):
        return con.execute('SELECT * FROM read_parquet(?)',[str(bundle.reader.file(report['outputs'][name+'.parquet']))]).df()
    frames={k:[] for k in ('phase_metrics','daily_metrics','tie_audit','trade_attribution','orders','nav')}
    with duckdb.connect() as con:
        for model in names:
            report=reports[model]
            for name in frames:
                frame=read(con,report,name)
                if name in ('trade_attribution','orders','nav'): frame['model']=model
                frames[name].append(frame)
        reversal_reused=(base['backtest_dates']==bundle.comparison['actual_date_range']
            and base['backtest_contract']==bundle.comparison['configuration']['groups']['C'])
        if reversal_reused:
            for name in ('phase_metrics','trade_attribution','orders','nav'):
                ref=bundle.comparison['outputs'][name+'.parquet']
                frame=con.execute('''SELECT * EXCLUDE("group") FROM read_parquet(?)
                    WHERE "group"='C' AND strategy='reversal' ''',[str(bundle.reader.file(ref))]).df()
                frame['model']='reversal'
                frames[name].append(frame)
    frames={k:pd.concat(v,ignore_index=True) for k,v in frames.items()}
    yearly=[]
    for (model,phase),nav in frames['nav'].groupby(['model','phase']):
        nav=nav.sort_values('date').reset_index(drop=True)
        orders=frames['orders'].loc[lambda f:f.model.eq(model)&f.phase.eq(phase)]
        for year,part in nav.groupby(nav.date.dt.year):
            initial=bundle.plan.backtest.initial_cash if part.index[0]==0 else nav.equity.iloc[part.index[0]-1]
            metrics=portfolio_metrics(part,orders.loc[orders.date.dt.year.eq(year)],initial)
            metrics.pop('attempts')
            yearly.append(dict(model=model,phase=phase,year=year,**metrics))
    daily=frames['daily_metrics']
    order_summary=frames['orders'].groupby(['model','phase','side','status'],dropna=False).size().reset_index(name='attempts')
    summaries=[];concentrations=[];losses=[]
    for model,group in frames['phase_metrics'].groupby('model',sort=False):
        row=dict(model=model,phases=len(group),positive_phases=int(group.total_return.gt(0).sum()))
        for metric in ('total_return','max_drawdown','costs','turnover','mean_invested_weight','mean_positions','empty_days','last_locked_value'):
            for q,label in ((0,'min'),(.25,'p25'),(.5,'median'),(.75,'p75'),(1,'max')):
                row[metric+'_'+label]=group[metric].quantile(q)
        row['phase0_return']=group.loc[group.phase.eq(0),'total_return'].iloc[0]
        days=daily.loc[daily.model.eq(model)&daily.stage.eq('diagnostic')]
        row.update(ic=days.ic.mean(),rank_ic=days.rank_ic.mean(),top4_quote=days.top4_return.mean(),rank_ic_dates=int(days.rank_ic.notna().sum()))
        ties=frames['tie_audit'].loc[lambda f:f.model.eq(model)&f.stage.eq('diagnostic')]
        row.update(boundary_tie_days=int(ties.boundary_tie_crosses.sum()),boundary_tie_seats=int(ties.boundary_slots.sum()),
            median_distinct_scores=ties.distinct_scores.median(),largest_boundary_tie=ties.boundary_tie_size.max())
        summaries.append(row)
        lots=frames['trade_attribution'].loc[lambda f:f.model.eq(model)]
        for phase,part in lots.groupby('phase'):
            negative=part.loc[part.net_pnl.lt(0)].sort_values('net_pnl')
            total=-negative.net_pnl.sum()
            concentrations.append(dict(model=model,phase=phase,losing_lots=len(negative),losses=total,
                top5_loss_share=-negative.head(5).net_pnl.sum()/total if total else 0.))
            if phase==0: losses.append(part.nsmallest(10,'net_pnl'))
    summary=pd.DataFrame(summaries)
    pairs=[(name,'M0') for name in names if name!='M0']
    if 'M3' in names: pairs.extend([('M3',name) for name in ('M1','M2') if name in names])
    if reversal_reused: pairs.extend((name,'reversal') for name in names)
    differences=[];uncertainty={}
    for left,right in pairs:
        tables=[frames['phase_metrics'].loc[lambda f:f.model.eq(name)].set_index('phase') for name in (left,right)]
        pd.testing.assert_index_equal(tables[0].index,tables[1].index)
        selected=['total_return','max_drawdown','costs','turnover','mean_invested_weight','last_locked_value']
        diff=(tables[0][selected]-tables[1][selected]).reset_index().assign(comparison=left+'-'+right)
        differences.append(diff)
        for stage in ('validation','diagnostic'):
            days=[daily.loc[daily.model.eq(name)&daily.stage.eq(stage)].sort_values('trade_date').set_index('trade_date') for name in (left,right)]
            pd.testing.assert_index_equal(days[0].index,days[1].index)
            if not days[0][['candidates','labels_observed']].equals(days[1][['candidates','labels_observed']]):
                raise ValueError('预测评价不是相同日期和候选分母')
            columns=['ic','rank_ic','top4_return']
            paired=pd.concat([days[0][columns].add_prefix('xgb_'),days[1][columns].add_prefix('reversal_')],axis=1).reset_index()
            key=left+'-'+right+':'+stage
            uncertainty[key]=(paired_uncertainty(paired,bundle.calendar) if len(paired)>=42 else
                dict(status='UNVERIFIED',reason='fewer than 42 market signal days for fixed block lengths'))
    root=bundle.settings.warehouse/'models'/bundle.plan.output['namespace']/bundle.plan.plan_hash/'comparisons'
    root.mkdir(parents=True,exist_ok=True)
    directory=Path(tempfile.mkdtemp(prefix='comparison-',dir=root))
    tables=dict(model_comparison=summary,phase_metrics=frames['phase_metrics'],phase_year_metrics=pd.DataFrame(yearly),daily_metrics=daily,
        tie_audit=frames['tie_audit'],portfolio_deltas=pd.concat(differences,ignore_index=True),
        order_outcomes=order_summary,loss_concentration=pd.DataFrame(concentrations),largest_phase0_losses=pd.concat(losses,ignore_index=True))
    outputs={}
    for name,frame in tables.items():
        path=directory/(name+'.parquet');parquet_new(frame,path);outputs[path.name]=file_reference(bundle.settings,path)
    json_new(directory/'paired_uncertainty.json',json_values(uncertainty))
    outputs['paired_uncertainty.json']=file_reference(bundle.settings,directory/'paired_uncertainty.json')
    bundle.check_protection()
    if implementation_record(IMPLEMENTATION_FILES)['files_sha256']!=implementation['files_sha256']:
        raise ValueError('比较期间实现变化，拒绝发布')
    report=dict(kind='price_volume_comparison_v1',schema_version=1,status='complete',research_ready=False,
        experiment_id=directory.name,plan_hash=bundle.plan.plan_hash,registration=registration,configuration=bundle.plan.record(),
        experiments=references,reversal_source=bundle.plan.inputs['corrected_comparison'] if reversal_reused else None,
        summary=summary.to_dict(orient='records'),validation=dict(same_sample_keys=True,same_rules=True,all_configured_models=True,
            reversal_reused=reversal_reused,m0_validation=base['validation']),
        outputs=outputs,implementation=implementation,versions=base['versions'],protection=bundle.protection_record(),
        elapsed_seconds=time.monotonic()-started,peak_working_set_bytes=peak_memory(),
        output_bytes=sum((directory/name).stat().st_size for name in outputs),
        known_limits=base['known_limits']+['21 phases are dependent; overlapping stock-day labels are not independent experiments.',
            'Block intervals are historical sensitivity diagnostics, not proof of a future investment advantage.'])
    json_new(directory/'comparison.json',json_values(report))
    return json_values(dict(comparison=file_reference(bundle.settings,directory/'comparison.json'),summary=report['summary']))
