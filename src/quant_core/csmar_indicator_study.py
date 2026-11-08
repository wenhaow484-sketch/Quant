"""只在已发布覆盖验收之后，对预登记指标接上原冻结标签及日度诊断。"""
from datetime import date,timedelta
import json
from pathlib import Path
import time

import duckdb
import numpy as np
import pandas as pd

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_diagnostic_inputs import DiagnosticInputs
from .csmar_indicator_history import POLICY,checkpoint
from .csmar_indicator_pit import dependencies
from . import csmar_indicator_quality as quality_module
from .csmar_indicator_quality import QUALITY,pair_day,panel_inputs,quality
from .experiment_inputs import json_values
from .experiment_runner import PROJECTION,audit_sample_times
from .experiment_samples import KEYS,attach_features,classify_samples
from .factor_diagnostics import diagnostic_publication_summary,evaluate_factor_day
from .factor_registry import FACTOR_IDS
from .lake import json_new,parquet_new,sha256,utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .published_experiments import research_sources

STUDY='csmar_indicator_diagnostic_v2'
RELEASE=PROJECT_ROOT/'config/csmar_indicator_history_release_v2.json'


def checked_quality(settings):
    reader,path,panel,months,parts=panel_inputs(settings)
    deps=dict(panel=file_reference(settings,path),implementation=sha256(Path(quality_module.__file__)))
    qpath=settings.reports/QUALITY/fingerprint(deps)/'manifest.json'
    q=read(qpath)
    if q['dependencies']!=deps or q['statistics']['months']!=70 or not q['statistics']['matched_v1_signal_cells']:
        raise ValueError('覆盖或逐键验收不完整')
    for ref in q['outputs'].values():
        reader.file(ref)
    return reader,path,panel,months,parts,qpath


def block_mean(values,width,repeats,seed):
    """与原相邻交易日区块重采样相同；前缀和保持缺失日期位置，也计末端截短区块。"""
    x=np.asarray(values,dtype=float)
    if len(x)<width or not np.isfinite(x).any():
        return [None,None]
    starts=np.random.default_rng(seed).integers(0,len(x)-width+1,size=(repeats,int(np.ceil(len(x)/width))))
    lengths=np.full(starts.shape[1],width)
    lengths[-1]=len(x)-width*(len(lengths)-1)
    ends=starts+lengths
    known=np.isfinite(x)
    sums=np.r_[0.,np.cumsum(np.where(known,x,0.))]
    counts=np.r_[0,np.cumsum(known)]
    n=(counts[ends]-counts[starts]).sum(axis=1)
    means=(sums[ends]-sums[starts]).sum(axis=1)[n>0]/n[n>0]
    return np.quantile(means,[.025,.975]).tolist() if len(means) else [None,None]


def diagnostic_day(pool,cols,policy,day):
    groups=policy['groups']
    minimum=policy['min_pairs']
    daily,tiers=[],[]
    complete=pool.dropna(subset=cols)
    for scope,frame in [('own',pool),('common',complete)]:
        for f in cols:
            stats,layers=evaluate_factor_day(frame,f,groups,minimum,trade_date=day)
            pairs=frame.loc[frame.observed & frame[f].notna(),[f,'label_open_post_20']]
            ic=pairs.iloc[:,0].corr(pairs.iloc[:,1]) if pd.notna(stats['rank_ic']) else None
            stats.update(scope=scope,ic=ic,base_candidates=len(pool),
                         immature=int((frame[f].notna() & frame.sample_reason.isin(
                             ['immature_at_cutoff','not_mature_at_actual_evaluation'])).sum()))
            daily.append(stats)
            tiers.extend(dict(r,scope=scope) for r in layers)
    return daily,tiers


def frozen_month(con,study,calendar,mart,extra,panel_path,cols):
    mark=study.reader.json(mart)
    if mark['acceptance']!=study.plan.inputs['acceptance']:
        raise ValueError('冻结月来源冲突')
    frame=con.execute('SELECT '+','.join(PROJECTION)+' FROM read_parquet(?)',
                      [str(study.reader.file(mark['partition']))]).df()
    if len(frame)!=mark['rows']:
        raise ValueError('冻结月行数冲突')
    audit_sample_times(frame,calendar)
    addition=con.execute('SELECT * FROM read_parquet(?)',[str(study.reader.file(extra[1]['partition']))]).df()
    frame=attach_features(frame,addition)
    features=con.execute('SELECT '+','.join(KEYS+['price_volume_valid','stage AS frozen_stage']+cols)+
                         ' FROM read_parquet(?)',[panel_path]).df()
    if len(frame)!=len(features):
        raise ValueError('原月候选分母不相等')
    prior=frame[KEYS].reset_index(drop=True)
    frame=frame.merge(features,on=KEYS,how='left',sort=False,validate='one_to_one',indicator=True)
    if not frame.pop('_merge').eq('both').all() or not prior.equals(frame[KEYS].reset_index(drop=True)):
        raise ValueError('财务连接改变冻结键或顺序')
    frame=classify_samples(frame,study.plan)
    if not frame.scorable.eq(frame.price_volume_valid).all() or not frame.stage.eq(frame.frozen_stage).all():
        raise ValueError('财务分母或阶段与原量价不同')
    return frame


def diagnostic_month(settings,study,calendar,mart,extra,path,cols,policy,at,out):
    with duckdb.connect(config={'threads':2,'memory_limit':'900MB'}) as con:
        con.execute("SET TimeZone='Asia/Shanghai'")
        frame=frozen_month(con,study,calendar,mart,extra,path,cols)
    frame=frame.loc[frame.stage.isin(policy['diagnostic_stages'])].copy()
    frame['observed'] &= frame.label_open_post_available_at_20.le(pd.Timestamp(at))
    frame.loc[~frame.observed & frame.sample_reason.eq('supervised'),'sample_reason']='not_mature_at_actual_evaluation'
    daily,tiers,pv=[],[],[]
    allcols=cols+list(FACTOR_IDS)
    pairs=[(i,j) for i in range(len(cols)) for j in range(len(cols),len(allcols))]
    for (stage,day),g in frame.groupby(['stage','trade_date'],sort=True):
        pool=g.loc[g.scorable]
        d,t=diagnostic_day(pool,cols,policy,day)
        daily.extend(dict(r,stage=stage) for r in d)
        tiers.extend(dict(r,stage=stage) for r in t)
        pv.extend((stage,day,*r) for r in pair_day(pool,allcols,pairs,policy['min_pairs']))
    reasons=frame.groupby(['stage','trade_date','scorable','sample_reason','label_open_post_status_20'],
                           dropna=False).size().rename('rows').reset_index()
    outputs={}
    for name,data in [('daily',pd.DataFrame(daily)),('tiers',pd.DataFrame(tiers)),('label_reasons',reasons),
                      ('price_volume',pd.DataFrame(pv,columns=['stage','trade_date','financial','price_volume','pairs','spearman']))]:
        outputs[name]=out/(name+'.parquet')
        parquet_new(data,outputs[name])
    return outputs,dict(rows=len(frame),base_candidates=int(frame.scorable.sum()),days=int(frame.trade_date.nunique()))


def summaries(daily,opts):
    records=[]
    for (scope,field),group in daily.groupby(['scope','factor_id']):
        group=group.sort_values('trade_date')
        parts=[('all_evaluated','all',group)]
        for stage,part in group.groupby('stage'):
            parts.append((stage,'all',part))
            parts.extend((stage,str(y),g) for y,g in part.groupby(part.trade_date.dt.year))
        for stage,year,part in parts:
            row=dict(scope=scope,indicator=field,stage=stage,year=year,days=len(part),
                     valid_days=int(part.rank_ic.count()),pairs=int(part.pairs.sum()),
                     flagged_days=int(part.status.ne('ok').sum()),positive_rank_ic=part.rank_ic.dropna().gt(0).mean())
            for metric in ('ic','rank_ic'):
                row[metric]=part[metric].mean()
                for w in opts['widths']:
                    lo,hi=block_mean(part[metric],w,opts['replicates'],opts['seed'])
                    row[f'{metric}_block{w}_low'],row[f'{metric}_block{w}_high']=lo,hi
            records.append(row)
    return pd.DataFrame(records)


def diagnostic(settings):
    reader,panel_path,panel,months,_,qpath=checked_quality(settings)
    policy=read(POLICY)
    evaluation=policy['evaluation']
    ref=research_sources()[policy['comparison']]['comparison']
    deps=dict(quality=file_reference(settings,qpath),panel=file_reference(settings,panel_path),baseline=ref,
              protocol=sha256(POLICY),implementation={n:sha256(Path(__file__).with_name(n+'.py')) for n in
              ('csmar_indicator_study','csmar_diagnostic_inputs','factor_diagnostics','experiment_samples','experiment_runner','ml_experiment')})
    key=fingerprint(deps)
    folder=settings.reports/STUDY/key
    folder.mkdir(parents=True,exist_ok=True)
    with exclusive_file_lock(settings.state/(STUDY+'.lock')):
        result=folder/'manifest.json'
        if result.exists():
            report=read(result)
            if report['dependencies']!=deps:
                raise ValueError('诊断发布引用冲突')
            for ref_out in report['outputs'].values():
                reader.file(ref_out)
            return result
        clock_path=folder/'evaluation_clock.json'
        if not clock_path.exists():
            json_new(clock_path,dict(evaluated_at=utc_now(),dependencies=deps))
        at=read(clock_path)['evaluated_at']
        study=DiagnosticInputs(settings,ref)
        marts,extras,calendar=study.marts,study.extras,study.calendar
        cols=panel['columns']
        monthly={}
        start=time.monotonic()
        with duckdb.connect() as con:
            for m,path in months.items():
                eligible=con.execute('SELECT count(*) FROM read_parquet(?) WHERE stage IN (SELECT unnest(?))',
                                     [path,evaluation['diagnostic_stages']]).fetchall()[0][0]
                if not eligible:
                    continue
                dest=folder/'months'/m
                checkpoint(settings,reader,dest,dict(run=key,as_of=at,month=m),lambda out:
                           diagnostic_month(settings,study,calendar,marts[m],extras[m],path,cols,evaluation,at,out))
                monthly[m]=file_reference(settings,dest/'manifest.json')
                if len(monthly)%4==0:
                    print(f'已完成诊断 {m}',flush=True)
        def aggregate(out):
            outputs={}
            with duckdb.connect() as con:
                for name in ('daily','tiers','price_volume','label_reasons'):
                    paths=[str(reader.file(reader.json(r)['outputs'][name])) for r in monthly.values()]
                    con.read_parquet(paths).create_view(name)
                daily=con.execute('SELECT * FROM daily ORDER BY trade_date,factor_id,scope').df()
                for name,query in [('strata_summary',"""SELECT stage,scope,factor_id,coalesce(year(trade_date)::VARCHAR,'all') AS year,
                     quantile,count(*) AS days,count(quote_return) quoted_days,sum(selected)::BIGINT selected,sum(observed)::BIGINT observed,
                     avg(quote_return) mean_daily_quote_return FROM tiers
                     GROUP BY GROUPING SETS ((stage,scope,factor_id,year(trade_date),quantile),(stage,scope,factor_id,quantile))"""),
                     ('price_volume_summary',"""SELECT stage,financial,price_volume,count(*) AS days,count(spearman) valid_days,
                     avg(spearman) mean_daily_spearman,sum(pairs)::BIGINT pairs FROM price_volume GROUP BY ALL""")]:
                    outputs[name]=quality_module.sql_output(con,query,out/(name+'.parquet'))
            summary=summaries(daily,evaluation['uncertainty'])
            outputs['summary']=out/'summary.parquet'
            parquet_new(summary,outputs['summary'])
            active=daily.loc[daily.scope.eq('own')]
            try:
                verdict=diagnostic_publication_summary(active,out,dict(factor_ids=cols),{})
            except ValueError:
                if not (out/'blocked.json').exists():
                    raise
                outputs['blocked']=out/'blocked.json'
                status='blocked'
            else:
                outputs['evaluation']=out/'evaluation.json'
                json_new(outputs['evaluation'],json_values(verdict))
                status='evaluated'
            return outputs,dict(status=status,dates=daily.trade_date.nunique(),months=len(monthly))
        agg=checkpoint(settings,reader,folder/'summary',dict(run=key,monthly=fingerprint(monthly)),aggregate)
        json_new(result,dict(kind=STUDY,id=key,dependencies=deps,months=monthly,outputs=agg['outputs'],
                             status=agg['statistics']['status'],calendar=study.clock,source_inputs=study.sources,
                             clock=file_reference(settings,clock_path),seconds=time.monotonic()-start,
                             training='not_run',portfolio='not_run',prospective=False))
        return result


def read_one(settings,args):
    reader,_,panel,months,parts=panel_inputs(settings)
    col=args.indicator.split('.')[-1]
    policy=read(POLICY)
    spec=next((s for s in policy['candidates'] if s['id'] in (args.indicator,'csmar.'+args.indicator)
               or s['id'].split('.')[-1]==args.indicator),None)
    if spec is None or args.month not in months:
        raise ValueError('未注册月份或指标')
    with duckdb.connect() as con:
        con.execute("SET TimeZone='Asia/Shanghai'")
        con.read_parquet(parts['states'],union_by_name=True).create_view('states')
        rows=con.execute(f"""SELECT p.trade_date::DATE,p.feature_available_at::VARCHAR,p.{col},p.state_day,
            s.period,s.{col}_day,s.{col}_status FROM read_parquet(?) p JOIN states s
            ON s.security_id=p.security_id AND s.starts=p.state_day WHERE p.security_id=? ORDER BY 1""",
            [months[args.month],args.security]).fetchall()
        con.read_parquet(parts['terms'],union_by_name=True).create_view('terms')
        con.read_parquet(parts['native'],union_by_name=True).create_view('native')
        evidence={}
        days=[]
        for day,stamp,value,state,period,announced,reason in rows:
            days.append(dict(trade_date=str(day),decision_at=stamp,value=value,state=str(state),period=period,
                             available_from=(str(date.fromisoformat(announced)+timedelta(days=1))+'T00:00:00+08:00')
                             if announced else None,status=reason))
            if str(state) in evidence or not period:
                continue
            native=con.execute('SELECT member,"offset" FROM native WHERE security_id=? AND period=? AND table_name=?',
                               [args.security,period,spec['id'].split('.')[1]]).fetchall()
            items=[]
            for term,end in dependencies(spec,date.fromisoformat(period)):
                trace=con.execute("""SELECT reason,detail FROM terms WHERE security_id=? AND period=? AND term=?
                    AND first_used<=? ORDER BY first_used DESC LIMIT 1""",[args.security,end,term,state]).fetchall()
                items.append(dict(term=term,period=str(end),detail=json.loads(trace[0][1]) if trace and trace[0][1] else None,
                                  status=trace[0][0] if trace else 'not_requested_or_blocked_upstream'))
            evidence[str(state)]=dict(native=native,components=items)
    return json.dumps(dict(id=spec['id'],security=args.security,version=panel['id'],protocol=panel['dependencies']['protocol'],
                           purpose=policy['purpose'],days=days,provenance=evidence),ensure_ascii=False,default=str)


def verify(settings):
    refs=read(RELEASE)
    reader,path,panel,months,parts,qpath=checked_quality(settings)
    if refs['protocol_sha256']!=sha256(POLICY) or refs['panel']!=file_reference(settings,path) or refs['quality']!=file_reference(settings,qpath):
        raise ValueError('仓库引用与本地不一致')
    report=reader.json(refs['diagnostic'])
    if report['dependencies']['quality']!=refs['quality'] or report['dependencies']['panel']!=refs['panel']:
        raise ValueError('诊断来源不一致')
    for m in report['months'].values():
        for ref in reader.json(m)['outputs'].values():
            reader.file(ref)
    for ref in report['outputs'].values():
        reader.file(ref)
    reader.json(report['clock'])
    return dict(panel_months=len(months),diagnostic_months=len(report['months']),status=report['status'],
                verified_files=len(reader.inputs),training=report['training'],portfolio=report['portfolio'])


def run(settings,args):
    if args.command=='quality':
        return quality(settings)
    if args.command=='diagnose':
        return diagnostic(settings)
    if args.command=='verify':
        return verify(settings)
    if args.command=='read':
        return read_one(settings,args)
    raise ValueError('unknown command')
