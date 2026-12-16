"""追加式预测和成熟评价；实际生成时间不可由请求参数指定。"""
from contextlib import contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import uuid

import duckdb
import numpy as np
import pandas as pd

from .experiment_inputs import json_values, read_experiment, ExperimentInputs
from .experiment_plan import ExperimentPlan, ModelSpec, checked_reference, exact_keys
from .experiment_samples import KEYS, named_matrix
from .experiment_runner import read_month, key_bytes
from .frozen_source import implementation_record
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.artifacts import file_reference
from .reference_quality import check_keys, left_join_preserving
from .replay_inputs import FrozenReader
from .top4_ranking import rank_candidates


def actual_now():
    return datetime.now(timezone.utc)


class MissedDecision(ValueError):
    """Actual scoring or commitment finished after the registered decision."""


def aware(value):
    t = pd.Timestamp(value)
    if pd.isna(t) or t.tzinfo is None:
        raise ValueError('留档时间须包含明确时区')
    return t


def classify_record(mode, generated_at, snapshot, model_record):
    """时序门；今天生成的旧日期预测不能标成真实前瞻。"""
    now, decision = aware(generated_at), aware(snapshot['planned_decision_at'])
    if mode not in ('historical_replay','late_generated','prospective'):
        raise ValueError('未知预测留档类别')
    if aware(snapshot['data_cutoff_at']) > now or aware(snapshot['created_at']) > now:
        raise ValueError('数据截止或快照创建时间晚于实际生成时间')
    if aware(model_record['actual_fit_completed_at']) > now:
        raise ValueError('所用模型尚未实际拟合完成')
    retrieved = snapshot['data_retrieved_at']
    if retrieved is not None and aware(retrieved) > now:
        raise ValueError('所用数据尚未实际获取')
    if mode == 'late_generated' and now < decision:
        raise ValueError('尚未过计划决策时间，不属于迟生成记录')
    if mode == 'prospective':
        if now >= decision:
            raise MissedDecision('已经过计划决策时间，不能标记prospective')
        if (snapshot['mode'] != 'incremental' or retrieved is None
                or snapshot['validation_status'] != 'verified_incremental_snapshot'
                or snapshot['quality_gaps'] or aware(model_record['fit_cutoff']) >= now):
            raise ValueError('缺少已验收增量快照/获取时点证据，真实前瞻未启动')
        if aware(snapshot['available_at']) > now:
            raise ValueError('输入在实际生成时尚不可得')
    return mode


def archive_root(settings):
    return settings.reports/'prediction_archive_v1'


@contextmanager
def exclusive_archive(root):
    root.mkdir(parents=True,exist_ok=True)
    lock = root/'.writer.lock'
    try:
        fd = os.open(lock,os.O_WRONLY|os.O_CREAT|os.O_EXCL)
    except FileExistsError as exc:
        raise ValueError('留档写锁存在；先核实在途进程，不能自动删除未知锁') from exc
    try:
        os.write(fd,str(os.getpid()).encode())
        os.close(fd)
        yield
    finally:
        lock.unlink()


def verify_archive(settings, *, reader=None):
    reader = reader or FrozenReader(settings)
    root = archive_root(settings)
    entries = []
    previous = None
    for index, path in enumerate(sorted((root/'events').glob('*.json')),1):
        if path.name != f'{index:08d}.json':
            raise ValueError('留档序号不连续，存在缺失或改写')
        ref = file_reference(settings,path)
        event = reader.json(ref)
        exact_keys(event,('schema_version','sequence','previous','record','committed_at_utc'),'留档事件')
        if (type(event['schema_version']) is not int or event['schema_version'] != 1
                or type(event['sequence']) is not int or event['sequence'] != index or event['previous'] != previous):
            raise ValueError('留档哈希链不一致')
        record = reader.json(event['record'])
        if type(record.get('schema_version')) is not int or record['schema_version'] != 1 or record.get('status') != 'complete':
            raise ValueError('留档记录未成功提交')
        if aware(record['generated_at_utc']) > aware(event['committed_at_utc']):
            raise ValueError('留档生成时间晚于提交时间')
        if record.get('record_mode')=='prospective' and aware(event['committed_at_utc'])>=aware(record['planned_decision_at']):
            raise ValueError('前瞻记录提交晚于决策')
        for item in [*record['outputs'].values(), *record['sources']]:
            reader.file(item,data_root=item.get('root')=='data_root')
        if record['kind'] not in ('prediction_record_v1','prediction_evaluation_v1'):
            raise ValueError('未知留档记录类型')
        if record['kind'] == 'prediction_evaluation_v1' and record['prediction_event'] not in [e['reference'] for e in entries if e['record']['kind']=='prediction_record_v1']:
            raise ValueError('评价没有引用此前已提交预测')
        entries.append(dict(reference=ref,event=event,record=record))
        previous = ref
    return entries


def _append(settings, kind, details, frame, sources, *, generated_at):
    """只写新UUID目录，事件是最后的提交标记；失败目录不进入链。"""
    root = archive_root(settings)
    with exclusive_archive(root):
        entries = verify_archive(settings)
        if kind=='prediction_record_v1' and details.get('deployment') and details['record_mode']=='prospective':
            for entry in entries:
                prior=entry['record']
                if (prior.get('deployment')==details['deployment'] and prior.get('record_mode')=='prospective'
                        and prior['planned_decision_at']==details['planned_decision_at']):
                    if prior['input_snapshot']!=details['input_snapshot']:
                        raise ValueError('该决策日已提交另一份前瞻输入')
                    return entry['reference']
        directory = root/'batches'/uuid.uuid4().hex
        directory.mkdir(parents=True,exist_ok=False)
        path = directory/'rows.parquet'
        parquet_new(frame,path)
        record = dict(schema_version=1,kind=kind,status='complete',**details,
            generated_at_utc=aware(generated_at).tz_convert('UTC').isoformat(),
            generated_at_local=aware(generated_at).tz_convert('Asia/Shanghai').isoformat(),
            timezone='Asia/Shanghai',timestamp_authority='local_system_clock_not_external_attestation',
            sources=sources,outputs={'rows':file_reference(settings,path)})
        json_new(directory/'record.json',json_values(record))
        record_ref = file_reference(settings,directory/'record.json')
        checked = FrozenReader(settings)
        for ref in sources:
            checked.file(ref,data_root=ref.get('root')=='data_root')
        checked.file(record['outputs']['rows'])
        committed=actual_now()
        if details.get('record_mode')=='prospective' and aware(committed)>=aware(details['planned_decision_at']):
            raise MissedDecision('已经过计划决策时间，不能提交prospective')
        event = dict(schema_version=1,sequence=len(entries)+1,
            previous=entries[-1]['reference'] if entries else None,record=record_ref,
            committed_at_utc=committed.isoformat())
        target = root/'events'/f'{len(entries)+1:08d}.json'
        target.parent.mkdir(exist_ok=True)
        def check_deadline():
            if aware(actual_now())>=aware(details['planned_decision_at']):
                raise MissedDecision('已经过计划决策时间，不能发布prospective')
        if details.get('record_mode')=='prospective':
            json_new(target,event,before_publish=check_deadline)
        else:
            json_new(target,event)
        return file_reference(settings,target)


def create_replay_snapshot(settings, experiment_ref, cell, signal_date):
    """从冻结Mart重建一个历史候选日；只创建历史重放快照，不能升级成增量。"""
    reader = FrozenReader(settings)
    source = read_experiment(settings,experiment_ref,reader=reader)
    if source['kind'] != 'scheduled_experiment_v1' or cell not in source['cells']:
        raise ValueError('需要已发布四格实验及明确单元')
    plan = ExperimentPlan.from_record(source['configuration'])
    bundle = ExperimentInputs(settings,plan)
    day = pd.Timestamp(signal_date)
    if str(day.date()) != signal_date or day not in bundle.calendar:
        raise ValueError('信号日期格式/市场日不符')
    period = signal_date[:7]
    feature_refs = {Path(ref['path']).stem:ref for ref in source['feature_partitions']}
    if period not in feature_refs:
        raise ValueError('信号日不在已发布特征范围')
    feature = bundle.reader.json(feature_refs[period])
    with duckdb.connect() as con:
        con.execute("SET TimeZone='Asia/Shanghai'")
        frame = read_month(con,bundle,period,feature)
        assignment = con.execute('SELECT * FROM read_parquet(?) WHERE cell=? AND signal_date=?',
            [str(reader.file(source['outputs']['model_assignments.parquet'])),cell,day]).df()
    if len(assignment) != 1:
        raise ValueError('该日没有唯一的已发布模型版本')
    model = next(m for m in source['model_versions'] if m['model_version']==assignment.model_version.iloc[0])
    frame = frame.loc[frame.scorable & frame.trade_date.eq(day)]
    if len(frame) != int(assignment.candidates.iloc[0]):
        raise ValueError('历史快照候选与原发布不一致')
    import hashlib
    if hashlib.sha256(key_bytes(frame)).hexdigest() != assignment.keys_sha256.iloc[0]:
        raise ValueError('历史快照候选键与原发布不同')
    directory = archive_root(settings)/'snapshots'/('replay-'+uuid.uuid4().hex)
    directory.mkdir(parents=True,exist_ok=False)
    path = directory/'candidates.parquet'
    parquet_new(frame[KEYS+model['feature_names']+['feature_available_at','earliest_decision_at']],path)
    # 读取依赖月质量清单指向的Raw实际获取时间；缺证据保持未知。
    retrieved = []
    for month in feature['dependencies']['sources']:
        if not month['path'].endswith('.json'):
            continue
        metadata = bundle.reader.json(month)
        for item in metadata.get('inputs',[]):
            if isinstance(item,dict) and 'manifest_path' in item and 'manifest_sha256' in item:
                raw = bundle.reader.json(dict(path=item['manifest_path'],sha256=item['manifest_sha256']))
                if raw.get('fetched_at'):
                    retrieved.append(aware(raw['fetched_at']))
    record = dict(schema_version=1,kind='prediction_input_snapshot_v1',status='complete',mode='historical_replay',
        signal_date=signal_date,data_cutoff_at=(day+pd.Timedelta(hours=15)).tz_localize('Asia/Shanghai').isoformat(),
        available_at=(day+pd.Timedelta(hours=15,minutes=1)).tz_localize('Asia/Shanghai').isoformat(),
        data_retrieved_at=max(retrieved).isoformat() if retrieved else None,
        retrieval_range=[min(retrieved).isoformat(),max(retrieved).isoformat()] if retrieved else None,
        created_at=actual_now().isoformat(),planned_decision_at=assignment.entry_at.iloc[0].isoformat(),
        model_version=model['model_version'],experiment=experiment_ref,cell=cell,
        candidate_count=len(frame),candidate_keys_sha256=assignment.keys_sha256.iloc[0],
        candidates=file_reference(settings,path),calendar_dates=bundle.calendar.strftime('%Y-%m-%d').tolist(),
        validation_status='verified_frozen_replay_not_historical_PIT',
        quality_gaps=['historical_arrival_assumed','not_an_incremental_snapshot']+([] if retrieved else ['retrieval_time_not_proven']),
        sources=[experiment_ref,feature_refs[period],*bundle.reader.inputs.values()])
    bundle.check_protection()
    json_new(directory/'snapshot.json',json_values(record))
    return file_reference(settings,directory/'snapshot.json')


def score_snapshot(reader,source,model_record,frame,plan):
    import xgboost as xgb
    if xgb.__version__!=source['versions']['xgboost']:
        raise ValueError('预测运行依赖与模型来源不同')
    model=xgb.Booster()
    model.load_model(reader.file(model_record['model']))
    model.set_param({'nthread':plan.training['parameters']['nthread']})
    matrix,_=named_matrix(frame,ModelSpec(model_record['feature_model'],tuple(model_record['feature_names'])))
    ranked=rank_candidates(frame.assign(xgb=model.inplace_predict(matrix)),'xgb',plan.backtest)
    scores=ranked[['stock_code','trade_date','security_id','xgb','rank','tie_key']].rename(columns={'xgb':'score'})
    if not np.isfinite(scores.score).all() or len(scores)!=len(frame):
        raise ValueError('完整预测分数不合法')
    return scores


def capture_prediction(settings, request):
    import hashlib
    exact_keys(request,('schema_version','snapshot','mode'),'预测留档请求')
    if type(request['schema_version']) is not int or request['schema_version']!=1:
        raise ValueError('不支持的留档schema')
    checked_reference(request['snapshot'])
    if request['mode'] not in ('historical_replay','late_generated','prospective'):
        raise ValueError('未知预测留档类别')
    reader=FrozenReader(settings)
    snapshot=reader.json(request['snapshot'])
    if snapshot.get('kind')!='prediction_input_snapshot_v1' or snapshot.get('status')!='complete':
        raise ValueError('预测输入快照未验收')
    source=read_experiment(settings,snapshot['experiment'],reader=reader)
    if source['kind']!='scheduled_experiment_v1' or snapshot['cell'] not in source['cells']:
        raise ValueError('模型来源或四格名称不符')
    models=[m for m in source['model_versions'] if m['model_version']==snapshot['model_version']]
    if len(models)!=1:
        raise ValueError('模型版本不唯一')
    model_record=models[0]
    plan=ExperimentPlan.from_record(source['configuration'])
    policy=snapshot['cell'].removeprefix(model_record['feature_model']+'_')
    decision=aware(snapshot['planned_decision_at'])
    if snapshot.get('mode')=='incremental' or request['mode']=='prospective':
        if snapshot.get('mode')!='incremental' or not snapshot.get('deployment'):
            raise ValueError('真实前瞻要求独立登记及接收凭证')
        from .forward_campaign import verify_snapshot
        verify_snapshot(settings,reader,snapshot,model_record)
    elif not any(w['policy']==policy and aware(w['valid_from'])<=decision<aware(w['valid_to']) for w in model_record['prediction_windows']):
        raise ValueError('模型不在该计划入场时点的有效窗口')
    calendar=pd.DatetimeIndex(pd.to_datetime(snapshot['calendar_dates']))
    day=pd.Timestamp(snapshot['signal_date'])
    if not calendar.is_unique or not calendar.is_monotonic_increasing or day not in calendar:
        raise ValueError('快照市场日历不完整或无序')
    pos=calendar.get_loc(day)
    if pos+1>=len(calendar) or decision.tz_convert('Asia/Shanghai').tz_localize(None)!=calendar[pos+1]+pd.Timedelta(hours=9,minutes=30):
        raise ValueError('计划决策不是下一市场日开盘')
    for ref in snapshot['sources']:
        reader.file(ref,data_root=ref.get('root')=='data_root')
    with duckdb.connect() as con:
        con.execute("SET TimeZone='Asia/Shanghai'")
        frame=con.execute('SELECT * FROM read_parquet(?)',[str(reader.file(snapshot['candidates']))]).df()
    check_keys(frame,KEYS)
    if (len(frame)!=snapshot['candidate_count'] or not frame.trade_date.eq(day).all()
            or hashlib.sha256(key_bytes(frame)).hexdigest()!=snapshot['candidate_keys_sha256']
            or not frame.earliest_decision_at.eq(decision).all() or not frame.feature_available_at.lt(decision).all()):
        raise ValueError('完整候选键/时序与快照不符')
    scores=score_snapshot(reader,source,model_record,frame,plan)
    reader.confirm_unchanged()
    generated=actual_now()
    mode=classify_record(request['mode'],generated,snapshot,model_record)
    return _append(settings,'prediction_record_v1',dict(record_mode=mode,input_snapshot=request['snapshot'],
        deployment=snapshot.get('deployment'),
        data_cutoff_at=snapshot['data_cutoff_at'],data_retrieved_at=snapshot['data_retrieved_at'],
        data_age_seconds=(aware(generated)-aware(snapshot['data_cutoff_at'])).total_seconds(),
        data_fetch_delay_seconds=(aware(snapshot['data_retrieved_at'])-aware(snapshot['data_cutoff_at'])).total_seconds() if snapshot['data_retrieved_at'] else None,
        generation_minus_decision_seconds=(aware(generated)-decision).total_seconds(),
        missing_features={name:int(frame[name].isna().sum()) for name in model_record['feature_names']},
        model=model_record['model'],model_version=model_record['model_version'],training_start=model_record['training_start'],
        fit_cutoff=model_record['fit_cutoff'],actual_model_fit_at=model_record['actual_fit_completed_at'],
        configuration=plan.record(),configuration_hash=plan.plan_hash,source_implementation=source['implementation'],
        archive_implementation=implementation_record(('prediction_archive.py',)),target=plan.label,
        planned_decision_at=snapshot['planned_decision_at'],candidate_count=len(scores),
        candidate_keys_sha256=snapshot['candidate_keys_sha256'],validation_status=snapshot['validation_status'],
        quality_gaps=snapshot['quality_gaps'],cell=snapshot['cell']),scores,
        list(reader.inputs.values()),generated_at=generated)


def append_evaluation(settings, prediction_event, labels_ref, *, evidence=()):
    checked_reference(prediction_event);checked_reference(labels_ref)
    reader=FrozenReader(settings)
    entries=verify_archive(settings,reader=reader)
    matches=[e for e in entries if e['reference']==prediction_event and e['record']['kind']=='prediction_record_v1']
    if len(matches)!=1:
        raise ValueError('评价必须引用已提交的预测，不得替换预测')
    prediction=matches[0]['record']
    generated=actual_now()
    with duckdb.connect() as con:
        con.execute("SET TimeZone='Asia/Shanghai'")
        scores=con.execute('SELECT * FROM read_parquet(?)',[str(reader.file(prediction['outputs']['rows']))]).df()
        label=prediction['target'];cols=KEYS+[label['name'],label['maturity'],label['valid']]
        labels=con.execute('SELECT '+','.join(cols)+' FROM read_parquet(?)',[str(reader.file(labels_ref))]).df()
    joined=left_join_preserving(scores,labels,KEYS)
    mature=pd.to_datetime(joined[label['maturity']]).le(aware(generated))
    observed=mature & joined[label['valid']].fillna(False) & joined[label['name']].notna()
    if not np.isfinite(joined.loc[observed,label['name']]).all():
        raise ValueError('已成熟标签含非有限值')
    joined['observed_at_evaluation']=observed
    known=joined.loc[observed]
    metrics=dict(candidates=len(joined),observed=len(known),unobserved=int((~observed).sum()),
        ic=known.score.corr(known[label['name']]) if len(known)>=3 and known.score.nunique()>1 and known[label['name']].nunique()>1 else None,
        rank_ic=known.score.rank(method='average').corr(known[label['name']].rank(method='average')) if len(known)>=3 and known.score.nunique()>1 and known[label['name']].nunique()>1 else None,
        top4_observed_quote_mean=known.loc[known['rank'].le(4),label['name']].mean())
    # 未成熟的未来值不落入评价值列；原标签来源仍由独立哈希保留。
    joined.loc[~observed,label['name']]=np.nan
    reader.confirm_unchanged()
    return _append(settings,'prediction_evaluation_v1',dict(prediction_event=prediction_event,labels=labels_ref,
        evaluation_status='mature_subset' if len(known) else 'pending_no_mature_labels',metrics=json_values(metrics)),joined,
        [prediction_event,labels_ref,prediction['outputs']['rows'],*evidence],generated_at=generated)
