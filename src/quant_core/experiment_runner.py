"""一套训练/预测/回测流水线，通过列名支持3、4、5个特征。"""
from collections import defaultdict
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import platform
import tempfile
import time

import duckdb
import numpy as np
import pandas as pd

from .contract_replay import independent_accounts
from .experiment_evaluation import evaluate_prediction_day, prediction_summaries
from .experiment_features import feature_partition
from .experiment_inputs import json_values, read_experiment
from .experiment_plan import BASE_FEATURES, EXTRA_FEATURES
from .experiment_samples import KEYS, attach_features, classify_samples, named_matrix
from .frozen_source import implementation_record
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.artifacts import file_reference
from .ml_experiment import evaluate_day
from .replay_inputs import load_execution_bars
from .top4_attribution import reconcile
from .top4_portfolio import portfolio_metrics, simulate

IMPLEMENTATION_FILES = ('experiment_plan.py','experiment_inputs.py','experiment_features.py','price_volume_features.py',
    'experiment_samples.py','experiment_evaluation.py','experiment_runner.py','experiment_compare.py',
    'ml_experiment.py','ml_mart.py','open_returns.py','frozen_source.py','frozen_inputs.py','replay_inputs.py',
    'contract_replay.py','backtest_contract.py','top4_ranking.py','top4_portfolio.py','top4_attribution.py','top4_research.py')
PROJECTION = [*KEYS,*BASE_FEATURES,'entry_candidate','features_valid','historical_entry_candidate','is_st',
    'is_suspended','identity_warning','feature_available_at','earliest_decision_at','label_open_post_20',
    'label_open_post_valid_20','label_open_post_status_20','label_open_post_available_at_20',
    'label_open_post_entry_date','label_open_post_exit_date_20','research_ready']


def audit_sample_times(frame,calendar):
    positions=calendar.get_indexer(pd.DatetimeIndex(frame.trade_date))
    if (positions<0).any() or frame.duplicated(KEYS).any() or frame.duplicated(['security_id','trade_date']).any() or frame.research_ready.ne(False).any():
        raise ValueError('候选键、市场日期或研究准入不符')
    def shifted(n):
        return pd.Series(calendar.take(np.minimum(positions+n,len(calendar)-1)),index=frame.index).where(positions+n<len(calendar))
    def equal(a,b): pd.testing.assert_series_equal(a,b,check_names=False,check_dtype=False)
    equal(frame.label_open_post_entry_date,shifted(1))
    equal(frame.label_open_post_exit_date_20,shifted(21))
    equal(frame.feature_available_at,(frame.trade_date+pd.Timedelta(hours=15,minutes=1)).dt.tz_localize('Asia/Shanghai'))
    equal(frame.earliest_decision_at,(shifted(1)+pd.Timedelta(hours=9,minutes=30)).dt.tz_localize('Asia/Shanghai'))
    equal(frame.label_open_post_available_at_20,(shifted(21)+pd.Timedelta(hours=15,minutes=1)).dt.tz_localize('Asia/Shanghai'))
    equal(frame.label_open_post_valid_20,frame.label_open_post_20.notna())
    if not np.isfinite(frame.label_open_post_20.dropna()).all(): raise ValueError('原标签含非有限数')
    expected=frame.historical_entry_candidate.fillna(False)&frame.is_st.eq(False).fillna(False)&frame.is_suspended.eq(False).fillna(False)&~frame.identity_warning.fillna(True)
    equal(frame.entry_candidate,expected)


def read_month(con,bundle,period,features):
    month,path=bundle.month(period)
    frame=con.execute('SELECT '+','.join(PROJECTION)+' FROM read_parquet(?)',[str(path)]).df()
    if len(frame)!=month['rows']: raise ValueError('原Mart行数变化')
    audit_sample_times(frame,bundle.calendar)
    part=con.execute('SELECT * FROM read_parquet(?)',[str(bundle.reader.file(features['partition']))]).df()
    frame=attach_features(frame,part)
    return classify_samples(frame,bundle.plan)


def key_bytes(frame):
    return frame[KEYS].to_csv(index=False,header=False,date_format='%Y-%m-%d',lineterminator='\n').encode('utf-8')


def new_experiment_directory(bundle,name):
    root=bundle.settings.warehouse/'models'/bundle.plan.output['namespace']/bundle.plan.plan_hash/name
    root.mkdir(parents=True,exist_ok=True)
    return Path(tempfile.mkdtemp(prefix='run-',dir=root))


def baseline_design_matches(bundle):
    p,b=bundle.plan,bundle.baseline
    return (p.training['parameters']==b['spec']['model_parameters'] and p.training['rounds']==b['num_boost_round']
        and [d.isoformat() for d in p.boundaries]==[b['spec'][k] for k in ('train_start','validation_start','test_start','test_end')]
        and pd.Timestamp(p.dates['signal_start'])==bundle.data_days[0]
        and pd.Timestamp(p.dates['signal_end'])==bundle.data_days[-1])


def assert_m0_portfolio(bundle,frames):
    with duckdb.connect() as con:
        for name,new in zip(('nav','orders','holdings'),frames):
            ref=bundle.comparison['outputs'][name+'.parquet']
            old=con.execute('''SELECT * EXCLUDE("group") FROM read_parquet(?)
                WHERE "group"='C' AND strategy='xgb' ''',[str(bundle.reader.file(ref))]).df()
            old['strategy']='M0'
            # 旧A/B/C合表由A带入此列；C中必须全空，不能抹去任何有值字段。
            if name=='orders' and 'day_volume' in old and 'day_volume' not in new and old.day_volume.isna().all():
                old=old.drop(columns='day_volume')
            if set(old.columns)!=set(new.columns):
                raise ValueError(f'M0与C账本字段不一致 {name}')
            keys=['strategy','phase','date']+(['side','security_id'] if name=='orders' else ['security_id'] if name=='holdings' else [])
            pd.testing.assert_frame_equal(new.sort_values(keys).reset_index(drop=True)[old.columns],
                old.sort_values(keys).reset_index(drop=True),check_dtype=False,rtol=1e-12,atol=1e-8)


def fit_named_model(plan,spec,x,y):
    """静态及定期更新共用同一具名XGBoost拟合；重复字节必须一致。"""
    import xgboost as xgb
    matrix=xgb.QuantileDMatrix(x,label=y,feature_names=list(spec.feature_names),missing=np.nan,
        max_bin=plan.training['parameters']['max_bin'],nthread=plan.training['parameters']['nthread'])
    train_start=time.monotonic()
    model=xgb.train(plan.training['parameters'],matrix,num_boost_round=plan.training['rounds'])
    again=xgb.train(plan.training['parameters'],matrix,num_boost_round=plan.training['rounds'])
    model_bytes=bytes(model.save_raw(raw_format='ubj'))
    if model_bytes!=bytes(again.save_raw(raw_format='ubj')): raise ValueError('重复拟合模型字节不一致')
    fit_seconds=time.monotonic()-train_start
    return model,again,model_bytes,fit_seconds


def run_continuous_portfolio(bundle,model_name,picks,save,*,progress=print,check_legacy=False):
    """完整信号序列只初始化一次账户/全局相位，模型更新时间不进入撮合器。"""
    plan=bundle.plan
    days=bundle.calendar[(bundle.calendar>=plan.boundaries[2].tz_localize(None)) &
        (bundle.calendar<plan.boundaries[3].tz_localize(None)) & (bundle.calendar<=pd.Timestamp(plan.dates['data_end']))]
    if len(days)<=plan.backtest.hold_market_days: raise ValueError('诊断区间不足一个计划持仓周期')
    prior=bundle.calendar[bundle.calendar<days[0]][-1]
    if not pd.Timestamp(plan.dates['signal_start'])<=prior<=pd.Timestamp(plan.dates['signal_end']):
        raise ValueError('回测缺少方案内首个信号日')
    bars,delisted,scope=load_execution_bars(bundle.reader,bundle.history,bundle.baseline['partitions'],bundle.calendar,
        set(picks.security_id),prior,days[-1],progress)
    signals={}
    for day,part in picks.groupby('trade_date'):
        signals[day]=[]
        for row in part.sort_values('rank').itertuples(index=False):
            bar=bars.get(day,{}).get(row.security_id)
            if bar is None or bar.stock_code!=row.stock_code: raise ValueError('新入选证券缺少所选冻结行情')
            signals[day].append((row.rank,row.security_id,row.stock_code,bar.close))
    frames=[[],[],[]];diagnostics=[];intents=[];metrics=[]
    for phase in plan.phases:
        cfg=replace(plan.backtest,phase=phase)
        actual=simulate(days,prior,bars,signals,model_name,phase,cfg.scenario,delisted,contract=cfg,diagnostics=diagnostics,intents=intents)
        for acc,frame in zip(frames,actual): acc.append(frame)
        metric=portfolio_metrics(actual[0],actual[1],cfg.initial_cash)
        attempts=metric.pop('attempts')
        metric.update(model=model_name,phase=phase,mean_positions=float(actual[0].positions.mean()),empty_days=int(actual[0].positions.eq(0).sum()))
        metric.update({f'{side}_{status}':sum(n for k,n in attempts.items() if k.startswith(side+':') and (k.endswith(':simulated')==(status=='filled')))
                       for side in ('buy','sell') for status in ('filled','rejected')})
        metrics.append(metric)
    frames=[pd.concat(items,ignore_index=True) for items in frames]
    if check_legacy: assert_m0_portfolio(bundle,frames)
    facts=bundle.reader.json(bundle.comparison['facts'])
    official={f['stock_code']:pd.Timestamp(f['date']) for f in facts['facts'] if f['kind']=='delisted'}
    lots,daily,blocked,errors=reconcile(*frames,official,initial_cash=plan.backtest.initial_cash)
    independent=independent_accounts(*frames,bars,days,plan.backtest)
    for name,frame in zip(('nav','orders','holdings'),frames): save(name,frame)
    for name,frame in dict(phase_metrics=pd.DataFrame(metrics),trade_attribution=lots,daily_reconciliation=daily,
        blocked_sales=blocked,volume_diagnostics=pd.DataFrame(diagnostics),order_intents=pd.DataFrame(intents)).items(): save(name,frame)
    return dict(metrics=metrics,errors=errors,independent=independent,scope=scope,days=days)


def run_one(bundle,spec,registration,audit_ref,feature_parts,*,parent=None,progress=print,peak_memory=lambda:None,
            month_reader=read_month,output_directory=None,output_kind='price_volume_experiment_v1'):
    import scipy
    import xgboost as xgb
    started=time.monotonic()
    plan=bundle.plan
    implementation=implementation_record(IMPLEMENTATION_FILES)
    versions=dict(python=platform.python_version(),numpy=np.__version__,pandas=pd.__version__,duckdb=duckdb.__version__,
                  xgboost=xgb.__version__,scipy=scipy.__version__)
    if versions!=bundle.baseline['versions']:
        raise ValueError('训练环境与原冻结基线不一致，禁止混合比较')
    exact=baseline_design_matches(bundle)
    if plan.training['baseline_check']=='required_exact' and not exact:
        raise ValueError('声明精确基线复现，但日期或模型参数已变化')
    arrays,labels,coverage=[],[],[]
    counts={s:{} for s in ('train','validation','diagnostic','outside')}
    month_counts={}
    hashes={s:{kind:hashlib.sha256() for kind in ('candidates','supervised')} for s in counts}
    train_input_hash=hashlib.sha256()
    added_missing=defaultdict(int)
    training_scan_rows=prediction_scan_rows=0
    directory=output_directory if output_directory is not None else new_experiment_directory(bundle,spec.name)
    outputs={}
    def save(name,frame):
        path=directory/(name+'.parquet');parquet_new(frame,path)
        outputs[path.name]=file_reference(bundle.settings,path)
    with duckdb.connect(config={'threads':4,'memory_limit':'1024MB','temp_directory':''}) as con:
        con.execute("SET TimeZone='Asia/Shanghai'")
        for period in bundle.selected_periods:
            frame=month_reader(con,bundle,period,feature_parts[period])
            training_scan_rows+=len(frame)
            by_stage={}
            for stage in counts:
                part=frame.loc[frame.stage.eq(stage)]
                c=part.sample_reason.value_counts().astype(int).to_dict();by_stage[stage]=c
                for key,n in c.items(): counts[stage][key]=counts[stage].get(key,0)+n
                hashes[stage]['candidates'].update(key_bytes(part.loc[part.scorable]))
                hashes[stage]['supervised'].update(key_bytes(part.loc[part.sample_reason.eq('supervised')]))
            month_counts[period]=by_stage
            daily=pd.DataFrame(dict(trade_date=frame.trade_date,stage=frame.stage,rows=1,entry=frame.entry_candidate,
                scorable=frame.scorable,missing_label=frame.scorable&~frame.label_open_post_valid_20,
                purged_label=frame.scorable&frame.sample_reason.eq('immature_at_cutoff'),
                supervised=frame.sample_reason.eq('supervised')&frame.stage.ne('outside')))
            coverage.append(daily.groupby(['trade_date','stage'],as_index=False).sum())
            fit=frame.loc[frame.stage.eq('train')&frame.sample_reason.eq('supervised')]
            if not fit.empty:
                x,y=named_matrix(fit,spec,plan.label['name']);arrays.append(x);labels.append(y)
                train_input_hash.update(key_bytes(fit));train_input_hash.update(np.ascontiguousarray(x).tobytes());train_input_hash.update(y.tobytes())
                for name in spec.feature_names: added_missing[name]+=int(fit[name].isna().sum())
            progress(dict(model=spec.name,training_month=period,supervised=len(fit)))
        if not arrays: raise ValueError('所选训练区间没有成熟监督样本')
        x=np.concatenate(arrays);y=np.concatenate(labels);arrays.clear();labels.clear()
        coverage=pd.concat(coverage,ignore_index=True)
        if spec.name=='M0' and exact:
            compatibility={('test' if s=='diagnostic' else s):v for s,v in counts.items()}
            if compatibility!=bundle.baseline['exclusions']: raise ValueError('M0监督/排除分母未复现原基线')
            original=con.execute('SELECT * FROM read_parquet(?)',[str(bundle.original_coverage)]).df()
            current=coverage.assign(stage=coverage.stage.replace({'diagnostic':'test'}))
            keys=['trade_date','stage']
            pd.testing.assert_frame_equal(current.sort_values(keys).reset_index(drop=True)[original.columns],
                original.sort_values(keys).reset_index(drop=True),check_dtype=False,check_exact=True)
        model,again,model_bytes,fit_seconds=fit_named_model(plan,spec,x,y)
        if spec.name=='M0' and exact and hashlib.sha256(model_bytes).hexdigest()!=bundle.baseline['model_sha256']:
            raise ValueError('M0模型未精确复现，后续扩展须停止定位')
        del x,y
        with (directory/'model.ubj').open('xb') as stream: stream.write(model_bytes)
        outputs['model.ubj']=file_reference(bundle.settings,directory/'model.ubj')
        if output_kind=='financial_static_cell_v2':
            again=xgb.Booster()
            again.load_model(str(directory/'model.ubj'))
            if again.feature_names!=list(spec.feature_names):
                raise ValueError('重新加载的财务实验模型特征不符')
        rows={k:[] for k in ('daily_metrics','tie_audit','selections','rank_tails','label_missing')}
        legacy_days=[];prediction_rows=0
        for period in bundle.selected_periods:
            # 由实际计划入场边界筛选，保留边界前一信号日所在月。
            if pd.Period(period,'M').end_time < plan.boundaries[1].tz_localize(None)-pd.Timedelta(days=40): continue
            frame=month_reader(con,bundle,period,feature_parts[period])
            prediction_scan_rows+=len(frame)
            frame=frame.loc[frame.scorable&frame.stage.isin(('validation','diagnostic'))].copy()
            if frame.empty: continue
            inp,_=named_matrix(frame,spec)
            frame['score']=model.inplace_predict(inp)
            if not np.array_equal(frame.score.to_numpy(),again.inplace_predict(inp)):
                raise ValueError('重复模型的全池预测不一致')
            if spec.name=='M0' and exact:
                old_ref=bundle.review['outputs']['rank_'+period+'.parquet']
                old=con.execute('SELECT stock_code,trade_date,security_id,stage,xgb FROM read_parquet(?)',[str(bundle.reader.file(old_ref))]).df()
                now=frame[KEYS+['stage','score']].assign(stage=frame.stage.replace({'diagnostic':'test'})).rename(columns={'score':'xgb'})
                pd.testing.assert_frame_equal(now.sort_values(KEYS).reset_index(drop=True)[old.columns],
                    old.sort_values(KEYS).reset_index(drop=True),check_dtype=False,check_exact=True)
            save('predictions_'+period,frame[KEYS+['stage','score']])
            prediction_rows+=len(frame)
            for (stage,day),group in frame.groupby(['stage','trade_date'],sort=True):
                result=evaluate_prediction_day(group,spec.name,plan.backtest)
                for key,value in zip(rows,result): rows[key].append(pd.DataFrame([value]) if isinstance(value,dict) else value)
                if spec.name=='M0':
                    reverse=evaluate_prediction_day(group,'reversal',plan.backtest,reversal=True)
                    for key,value in zip(rows,reverse): rows[key].append(pd.DataFrame([value]) if isinstance(value,dict) else value)
                    if exact:
                        legacy=evaluate_day(group.assign(xgb=group.score,momentum=group.mom_20))
                        legacy_days.append(dict(stage='test' if stage=='diagnostic' else stage,trade_date=day,
                            decision_year=group.earliest_decision_at.iloc[0].year,**legacy))
            progress(dict(model=spec.name,prediction_month=period,rows=len(frame)))
        if not prediction_rows: raise ValueError('所选阶段无可预测样本')
        if spec.name=='M0' and exact:
            original=con.execute('SELECT * FROM read_parquet(?)',[str(bundle.original_daily)]).df()
            actual=pd.DataFrame(legacy_days).sort_values('trade_date').reset_index(drop=True)
            pd.testing.assert_frame_equal(actual[original.columns],original.sort_values('trade_date').reset_index(drop=True),
                                          check_dtype=False,check_exact=True)
    rows={k:pd.concat(v,ignore_index=True) for k,v in rows.items()}
    for name,frame in rows.items(): save(name,frame)
    save('daily_coverage',coverage)
    summaries=prediction_summaries(rows['daily_metrics'],rows['rank_tails'])
    json_new(directory/'prediction_summaries.json',summaries)
    outputs['prediction_summaries.json']=file_reference(bundle.settings,directory/'prediction_summaries.json')
    picks=rows['selections'].loc[rows['selections'].model.eq(spec.name)&rows['selections'].stage.eq('diagnostic')]
    portfolio=run_continuous_portfolio(bundle,spec.name,picks,save,progress=progress,check_legacy=bool(spec.name=='M0' and exact))
    metrics,errors,independent,scope,days=(portfolio[k] for k in ('metrics','errors','independent','scope','days'))
    sample_hashes={s:{k:h.hexdigest() for k,h in kinds.items()} for s,kinds in hashes.items()}
    if parent is not None:
        if parent['sample_hashes']!=sample_hashes or parent['sample_counts']!=counts:
            raise ValueError('扩展模型主样本与M0不一致')
    if implementation_record(IMPLEMENTATION_FILES)['files_sha256']!=implementation['files_sha256']:
        raise ValueError('运行期间实现变化，拒绝发布')
    bundle.check_protection()
    validation=dict(repeat_model_bytes_exact=True,repeat_predictions_exact=True,reconciliation=errors,independent=independent,
        base_sample_same_as_m0=parent is not None or spec.name=='M0',
        m0_c_schema_note='Only the verified all-NULL day_volume column introduced by the old ABC union is omitted.',
        m0_original_model_scores_evaluation_exact=bool(spec.name=='M0' and exact),m0_corrected_c_financial_match=bool(spec.name=='M0' and exact))
    report=dict(kind=output_kind,schema_version=1,status='complete',research_ready=False,
        experiment_id=directory.name,model_name=spec.name,plan_hash=plan.plan_hash,configuration=plan.record(),registration=registration,
        feature_audit=audit_ref,feature_names=list(spec.feature_names),feature_partitions=[file_reference(bundle.settings,bundle.settings.warehouse/r['partition']['path']) for r in feature_parts.values()],
        parent_experiment=parent['_reference'] if parent is not None else plan.inputs['baseline'],
        sample_hashes=sample_hashes,sample_counts=counts,sample_counts_by_month=month_counts,training_matrix_sha256=train_input_hash.hexdigest(),
        input_order=plan.training['row_order'],input_dtype=plan.training['dtype'],training_missing=dict(added_missing),
        model_sha256=hashlib.sha256(model_bytes).hexdigest(),prediction_rows=prediction_rows,
        backtest_contract=plan.backtest.record(),backtest_dates=[str(days[0].date()),str(days[-1].date())],
        summary=dict(prediction=summaries,portfolio_median_return=float(pd.DataFrame(metrics).total_return.median()),
            portfolio_main_phase_return=float(metrics[0]['total_return'])),validation=validation,
        outputs=outputs,implementation=implementation,versions=versions,protection=bundle.protection_record(),
        fit_seconds=fit_seconds,elapsed_seconds=time.monotonic()-started,peak_working_set_bytes=peak_memory(),read_scope=scope,
        input_file_bytes=sum(p.stat().st_size for p in bundle.reader.inputs),output_bytes=sum((directory/name).stat().st_size for name in outputs),
        mart_rows_read=dict(training=training_scan_rows,prediction=prediction_scan_rows),
        known_limits=['Previously inspected historical diagnostic period; not a fresh blind test.',
            'Daily quote execution; auction capacity, queue fills and historical state arrival remain unverified.',
            'Economic post-adjusted exposure; actual share entitlements and delisting recovery remain unknown.'])
    json_new(directory/'experiment.json',json_values(report))
    return file_reference(bundle.settings,directory/'experiment.json')


def run_experiments(bundle,registration,models,audit_ref,*,baseline_ref=None,progress=print,peak_memory=lambda:None):
    if audit_ref is None: raise ValueError('先完成训练段特征审计，并显式提供--feature-audit路径及SHA')
    audit=bundle.reader.json(audit_ref)
    if audit.get('kind')!='price_volume_training_feature_audit_v1' or audit.get('status')!='complete' or audit['plan_hash']!=bundle.plan.plan_hash:
        raise ValueError('训练前特征审计未通过或方案不符')
    feature_parts={}
    actual=[]
    for period in bundle.selected_periods:
        ref,part=feature_partition(bundle,period,progress=lambda _:None)
        feature_parts[period]=part;actual.append(ref)
    if actual!=audit['features']: raise ValueError('训练特征与先验审计版本不一致')
    names=models or [m.name for m in bundle.plan.models]
    if len(names)!=len(set(names)): raise ValueError('不能重复指定模型')
    for name in names: bundle.plan.model(name)
    if 'M0' in names and names[0]!='M0': raise ValueError('M0必须先验证')
    parent=None
    if baseline_ref is not None:
        parent=read_experiment(bundle.settings,baseline_ref,reader=bundle.reader)
        if parent.get('model_name')!='M0' or parent['plan_hash']!=bundle.plan.plan_hash:
            raise ValueError('父模型必须为同方案M0')
        if bundle.plan.training['baseline_check']=='required_exact' and not all(parent['validation'].get(k) is True
                for k in ('m0_original_model_scores_evaluation_exact','m0_corrected_c_financial_match')):
            raise ValueError('父M0尚未通过原预测及C组合精确对账')
        parent['_reference']=baseline_ref
    if names[0]!='M0' and parent is None: raise ValueError('扩展实验须先提供已验收M0，不能绕过基线对账')
    refs=[]
    for name in names:
        ref=run_one(bundle,bundle.plan.model(name),registration,audit_ref,feature_parts,
                    parent=None if name=='M0' else parent,progress=progress,peak_memory=peak_memory)
        refs.append(ref)
        progress(dict(experiment_completed=name,manifest=ref))
        if name=='M0':
            parent=bundle.reader.json(ref);parent['_reference']=ref
    return dict(experiments=refs)
