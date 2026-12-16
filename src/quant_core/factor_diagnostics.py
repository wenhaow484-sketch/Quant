"""Explicit, partitioned single-factor diagnostics over immutable published inputs."""
from datetime import date
from itertools import combinations
import json
import platform
import time

import duckdb
import numpy as np
import pandas as pd

from .experiment_inputs import json_values
from .experiment_plan import exact_keys
from .experiment_runner import PROJECTION, audit_sample_times
from .experiment_samples import attach_features, classify_samples
from .factor_registry import FACTOR_IDS, factor_record
from .frozen_inputs import frozen_history_inputs
from .frozen_source import implementation_record
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .infra.publication import PublicationReader
from .published_experiments import PublishedStudy, research_sources
from .research_workflow import now

METHOD = 'single-factor-average-rank-v1'
FILES = ('factor_diagnostics.py','factor_registry.py','published_experiments.py','research_workflow.py',
         'experiment_samples.py','experiment_runner.py','ml_experiment.py','frozen_inputs.py','locking.py')


def validate_request(request):
    exact_keys(request, ('source_id','source','factor_ids','stage','start','end','groups','min_samples','method','implementation'), '诊断参数')
    if request['source_id'] not in research_sources() or request['source'] != research_sources()[request['source_id']]['comparison']:
        raise ValueError('诊断来源未登记或版本发生变化')
    factors = request['factor_ids']
    if not isinstance(factors, list) or not factors or any(not isinstance(f,str) or f not in FACTOR_IDS for f in factors) or len(set(factors)) != len(factors):
        raise ValueError('数据不足或公式未审核：只能诊断五个已登记因子')
    if request['stage'] not in ('validation','diagnostic') or request['method'] != METHOD:
        raise ValueError('评价阶段或方法不支持')
    if any(type(request[k]) is not int for k in ('groups','min_samples')) or not 2 <= request['groups'] <= 10 or not 3 <= request['min_samples'] <= 1000:
        raise ValueError('分层数或最小样本数超出范围')
    if date.fromisoformat(request['start']) > date.fromisoformat(request['end']):
        raise ValueError('诊断日期顺序错误')
    if request['implementation'] != implementation_record(FILES)['files_sha256']:
        raise ValueError('诊断实现已变化，请重新提交明确参数')


def make_request(source_id, factors, start, end, stage='diagnostic', groups=5, min_samples=20):
    return dict(source_id=source_id, source=research_sources()[source_id]['comparison'], factor_ids=list(factors),
                stage=stage,start=str(start),end=str(end),groups=groups,min_samples=min_samples,method=METHOD,
                implementation=implementation_record(FILES)['files_sha256'])


def evaluate_factor_day(frame, factor, groups=5, min_samples=20, *, trade_date=None, label_column='label_open_post_20'):
    """分组只看当日原始因子；平均秩同值同层，标签仅用于事后评价。"""
    values = frame[factor]
    valid = np.isfinite(values.to_numpy(dtype=float))
    selected = frame.loc[valid].copy()
    pairs = selected.loc[selected.observed]
    n, distinct = len(selected), selected[factor].nunique()
    flags = []
    if n < min_samples:
        flags.append('insufficient_factor_samples')
    if distinct < 2:
        flags.append('constant_or_empty_factor')
    elif distinct < groups:
        flags.append('insufficient_distinct_values')
    tie_share = float(selected[factor].value_counts().max()/n) if n else None
    if tie_share is not None and tie_share > 1/groups:
        flags.append('heavy_ties')
    rank_ic = np.nan
    if len(pairs) < min_samples:
        flags.append('insufficient_observed_pairs')
    elif pairs[factor].nunique() < 2 or pairs[label_column].nunique() < 2:
        flags.append('constant_factor_or_label_in_pairs')
    else:
        ranks = pairs[[factor,label_column]].rank(method='average')
        rank_ic = ranks.iloc[:,0].corr(ranks.iloc[:,1])
    buckets = pd.Series(np.nan, index=selected.index)
    if n >= min_samples and distinct >= 2:
        buckets = np.ceil(selected[factor].rank(method='average', ascending=False)/n*groups).clip(1,groups)
    present = int(buckets.nunique())
    if present != groups:
        flags.append('empty_strata')
    day = frame.trade_date.iloc[0] if trade_date is None else trade_date
    result = dict(trade_date=day, factor_id=factor, candidates=len(frame), factor_valid=n,
        factor_missing=len(frame)-n, labels_observed=int(frame.observed.sum()), pairs=len(pairs),
        distinct_values=int(distinct), max_tie_share=tie_share, rank_ic=rank_ic,
        strata_present=present, status=';'.join(flags) or 'ok')
    strata = []
    for group in range(1,groups+1):
        part = selected.loc[buckets.eq(group)]
        known = part.loc[part.observed, label_column]
        strata.append(dict(trade_date=day, factor_id=factor, quantile=group, selected=len(part),
                           observed=len(known), quote_return=known.mean(),
                           status='empty' if part.empty else 'no_observed_labels' if known.empty else 'ok'))
    return result, strata


def summarize(daily):
    records = []
    for (factor, year), part in daily.assign(year=daily.trade_date.dt.year).groupby(['factor_id','year']):
        valid = part.rank_ic.dropna()
        records.append(dict(factor_id=factor,year=int(year),days=len(part),valid_days=len(valid),
            rank_ic_mean=valid.mean(),rank_ic_sd=valid.std(),positive_rate=valid.gt(0).mean(),
            candidates=int(part.candidates.sum()),pairs=int(part.pairs.sum()),
            flagged_days=int(part.status.ne('ok').sum())))
    return pd.DataFrame(records)


def diagnostic_publication_summary(daily, directory, request, outputs):
    """共同候选上至少一项有可评价日。计算完成且全部不足时，只发布阻断明细。"""
    summary = {}
    for factor in request['factor_ids']:
        g = daily.loc[daily.factor_id.eq(factor)]
        valid = int(g.rank_ic.count())
        summary[factor] = dict(mean_rank_ic=g.rank_ic.mean(), valid_days=valid, days=len(g),
            candidates=int(g.candidates.sum()), pairs=int(g.pairs.sum()), flagged_days=int(g.status.ne('ok').sum()),
            evaluation_status='evaluated' if valid else 'insufficient_data')
    if not any(row['valid_days'] for row in summary.values()):
        json_new(directory/'blocked.json', json_values(dict(status='blocked', computation_status='complete',
            evaluation_status='insufficient_data', request=request, summary=summary, outputs=outputs)))
        raise ValueError('全部因子均无可评价日期（样本、成熟标签或横截面差异不足）；诊断明细保留，未发布成功报告')
    return summary


def compute_diagnostic(settings, request, directory, progress=lambda message:None):
    validate_request(request)
    started = time.perf_counter()
    evaluated_at = now()
    study = PublishedStudy(settings, request['source'])
    plan, reader = study.plan, study.reader
    if not plan.dates['signal_start'] <= request['start'] <= request['end'] <= plan.dates['signal_end']:
        raise ValueError('诊断信号日期超出冻结输入')
    marts, features, input_refs = study.diagnostic_inputs()
    _, _, _, calendar, snapshot = frozen_history_inputs(settings, plan.inputs['acceptance'])
    factors = request['factor_ids']
    days, strata, correlations, reasons, coverage = [], [], [], [], []
    periods = [p for p in sorted(marts) if request['start'][:7] <= p <= request['end'][:7]]
    for index, period in enumerate(periods):
        month = reader.json(marts[period])
        if month['acceptance'] != plan.inputs['acceptance'] or month['period'] != period:
            raise ValueError('月度Mart与已选数据版本冲突')
        progress(f'读取月分区 {period}（{index+1}/{len(periods)}）')
        with duckdb.connect(config={'threads':2,'memory_limit':'512MB','temp_directory':'',
                'autoload_known_extensions':False,'autoinstall_known_extensions':False}) as con:
            con.execute("SET TimeZone='Asia/Shanghai'")
            frame = con.execute('SELECT '+','.join(PROJECTION)+' FROM read_parquet(?)',
                                [str(reader.file(month['partition']))]).df()
            if len(frame) != month['rows']:
                raise ValueError('月度Mart行数不一致')
            audit_sample_times(frame, calendar)
            extra = con.execute('SELECT * FROM read_parquet(?)',
                                [str(reader.file(features[period][1]['partition']))]).df()
        frame = classify_samples(attach_features(frame, extra), plan)
        frame = frame.loc[frame.stage.eq(request['stage']) & frame.trade_date.between(request['start'],request['end'])].copy()
        # Actual generation time also bounds evaluation; never treat a future label as mature.
        frame['observed'] &= frame.label_open_post_available_at_20.le(pd.Timestamp(evaluated_at))
        frame.loc[~frame.observed & frame.sample_reason.eq('supervised'), 'sample_reason'] = 'not_mature_at_actual_evaluation'
        pool = frame.loc[frame.scorable].copy()
        coverage.append(dict(period=period, mart_stage_rows=len(frame), base_candidates=len(pool),
            entry_excluded=int((~frame.entry_candidate).sum()), base_features_missing=int((~frame.features_valid).sum()),
            labels_observed=int(pool.observed.sum())))
        for factor in factors:
            values = frame[factor]
            factor_status = frame[factor+'_status'] if factor+'_status' in frame else pd.Series(
                np.where(np.isfinite(values.to_numpy(dtype=float)), 'valid','missing_original_mart_cause_unrecorded'), index=frame.index)
            counts = frame.assign(factor_status=factor_status).groupby(['scorable','factor_status'],dropna=False).size()
            for (scorable, reason), count in counts.items():
                reasons.append(dict(period=period, kind='factor', factor_id=factor, in_base_pool=bool(scorable),reason=str(reason),rows=int(count)))
        for (why, raw), count in pool.loc[~pool.observed].groupby(['sample_reason','label_open_post_status_20'],dropna=False).size().items():
            reasons.append(dict(period=period,kind='label',factor_id='all',in_base_pool=True,reason=str(why)+' / '+str(raw),rows=int(count)))
        for day, group in pool.groupby('trade_date', sort=True):
            for factor in factors:
                stats, tiers = evaluate_factor_day(group, factor, request['groups'], request['min_samples'])
                days.append(stats); strata.extend(tiers)
            for left, right in combinations(factors, 2):
                pair = group[[left,right]].replace([np.inf,-np.inf],np.nan).dropna()
                valid = len(pair) >= request['min_samples'] and pair.nunique().gt(1).all()
                correlations.append(dict(trade_date=day,left=left,right=right,pairs=len(pair),
                    spearman=pair.rank(method='average').corr().iloc[0,1] if valid else np.nan,
                    status='ok' if valid else 'insufficient_or_constant'))
    if not days:
        raise ValueError('所选日期及阶段没有基础可预测候选，诊断阻断')
    daily = pd.DataFrame(days)
    tables = dict(daily=daily, strata=pd.DataFrame(strata), yearly=summarize(daily),
                  coverage=pd.DataFrame(coverage), reasons=pd.DataFrame(reasons),
                  correlations=pd.DataFrame(correlations,columns=['trade_date','left','right','pairs','spearman','status']))
    reader.confirm_unchanged()
    if request['implementation'] != implementation_record(FILES)['files_sha256']:
        raise ValueError('运行期间实现发生变化，禁止发布')
    outputs = {}
    for name, frame in tables.items():
        path = directory/(name+'.parquet')
        parquet_new(frame, path)
        outputs[name] = dict(path=path.name,sha256=sha256(path),rows=len(frame))
    summary = diagnostic_publication_summary(daily, directory, request, outputs)
    report = dict(kind='single_factor_diagnostic_v1',status='complete',research_ready=False,method=METHOD,
        generated_at=now(),evaluated_at=evaluated_at,request=request,source=study.reference,input_refs=input_refs,calendar=snapshot,
        factors=[factor_record(f) | dict(references=study.factor_sources(f)) for f in factors],outputs=outputs,summary=summary,
        implementation=implementation_record(FILES),versions=dict(python=platform.python_version(),pandas=pd.__version__,duckdb=duckdb.__version__),
        inputs=list(reader.inputs.values()),elapsed_seconds=time.perf_counter()-started,
        scope='原冻结实验基础可预测候选池；三动量须有效，扩展因子缺失不缩小基础分母；缺失审计另保留全部阶段Mart行。',
        maturity='原阶段末严格成熟门并受实际评价时间约束；日期仅筛选信号日，不改变标签终点。',
        interpretation='因子本身的事后报价诊断，不是模型增量或成本后组合；已接触历史、重叠标签、相位依赖及PIT限制不变。',
        binning='Q1为最高因子值；完整因子非缺失池平均秩分层，同值不拆分，空层保留；分层先于标签筛选。')
    json_new(directory/'report.json',json_values(report))
    return dict(path='report.json',sha256=sha256(directory/'report.json'))


def run_diagnostic(settings, store, research_id, request, progress=lambda message:None):
    with store.runner():
        return _run_diagnostic(settings,store,research_id,request,progress)


def _run_diagnostic(settings, store, research_id, request, progress):
    job_id, created = store.queue(research_id, request)
    job = next(row for row in store.jobs(research_id) if row['job_id'] == job_id)
    if not created:
        if job['state'] == 'complete':
            try:
                read_diagnostic(store,job,settings=settings)
            except (OSError,ValueError,KeyError):
                raise ValueError('已有报告或冻结来源未通过复核；不会重算或返回成功') from None
        return job
    try:
        directory = store.diagnostic_dir(job_id)
        task = store.task(research_id,job['request']['research_version'])
        if ('single_factor' not in task['proposal']['evaluations'] or task['proposal']['horizon'] != 20
                or not set(request['factor_ids']).issubset(task['proposal']['factor_ids'])):
            raise ValueError('任务周期或因子与允许的20日标签诊断不符')
        if any(link['reference'] != request['source'] for link in task['evidence'] if link['source_id']==request['source_id']):
            raise ValueError('当前配置与任务记录的冻结来源冲突，请显式建立新版本')
        store.update_job(job_id,'running','校验冻结来源')
        directory.mkdir(parents=True, exist_ok=False)
        def update(message):
            store.update_job(job_id,'running',message)
            progress(message)
        if request.get('method') == 'financial-disclosure-single-factor-v1':
            from .financial_diagnostics import compute_financial_diagnostic
            result = compute_financial_diagnostic(settings,request,directory,update)
        else:
            result = compute_diagnostic(settings,request,directory,update)
        store.update_job(job_id,'complete','诊断完成',result=result)
    except (ValueError,FileNotFoundError) as error:
        store.update_job(job_id,'blocked','输入或契约阻断',reason=str(error))
    except Exception as error:
        # No raw exception text: it may contain a local query or personal content.
        store.update_job(job_id,'failed','执行失败',reason=type(error).__name__+'；请检查本地输入及环境，不自动重试')
    return next(row for row in store.jobs(research_id) if row['job_id'] == job_id)


def read_diagnostic(store, job, *, settings):
    if job['state'] != 'complete' or not job['result']:
        raise ValueError('该诊断尚未成功发布')
    directory = store.diagnostic_dir(job['job_id'])
    path = directory/'report.json'
    if path.resolve() != path or sha256(path) != job['result']['sha256']:
        raise ValueError('诊断报告哈希不符')
    report = json.loads(path.read_text(encoding='utf-8'))
    original_request = {k:v for k,v in job['request'].items() if k not in ('research_id','research_version')}
    if report.get('status') != 'complete' or report.get('kind') != 'single_factor_diagnostic_v1' or report['request'] != original_request:
        raise ValueError('诊断报告与请求不匹配')
    for ref in report['outputs'].values():
        p = directory/ref['path']
        if p.resolve().parent != directory or sha256(p) != ref['sha256']:
            raise ValueError('诊断统计文件缺失或哈希不符')
    reader = PublicationReader(settings)
    for ref in report['inputs']:
        reader.file(ref, data_root=ref.get('root') == 'data_root')
    return report, directory
