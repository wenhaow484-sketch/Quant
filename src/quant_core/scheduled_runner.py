"""一份季度训练日程产生四格完整预测，再调用共用的连续账户引擎。"""
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import platform
import time

import duckdb
import numpy as np
import pandas as pd

from .experiment_evaluation import evaluate_prediction_day, prediction_summaries
from .experiment_features import feature_partition
from .experiment_inputs import json_values, read_experiment
from .experiment_runner import (IMPLEMENTATION_FILES, read_month, named_matrix, key_bytes,
    fit_named_model, run_continuous_portfolio, new_experiment_directory)
from .experiment_schedule import resolve_schedule, supervised_at, model_index_for_decisions, validate_fixed_quarterly_study
from .frozen_source import implementation_record
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .infra.artifacts import file_reference
from .reference_build import read_reference

SCHEDULED_FILES = (*IMPLEMENTATION_FILES, 'experiment_schedule.py', 'scheduled_runner.py',
    'scheduled_compare.py', 'reference_build.py', 'reference_diagnostics.py')


def now_utc():
    return datetime.now(timezone.utc).isoformat()


def prepare_fit(con, bundle, feature_parts, scheduled, progress):
    arrays = {s.name: [] for s in bundle.plan.models}
    digests = {s.name: hashlib.sha256() for s in bundle.plan.models}
    missing = {s.name: defaultdict(int) for s in bundle.plan.models}
    keys, labels, monthly = hashlib.sha256(), [], []
    scan_rows = 0
    for period in bundle.selected_periods:
        if period > scheduled['signal_date'][:7]:
            break
        frame = read_month(con, bundle, period, feature_parts[period])
        scan_rows += len(frame)
        fit = frame.loc[supervised_at(frame, scheduled['training_start'], scheduled['fit_cutoff'])]
        monthly.append(dict(period=period, candidates=int(frame.scorable.sum()), supervised=len(fit)))
        if fit.empty:
            continue
        encoded = key_bytes(fit)
        keys.update(encoded)
        for spec in bundle.plan.models:
            x, y = named_matrix(fit, spec, bundle.plan.label['name'])
            arrays[spec.name].append(x)
            digests[spec.name].update(encoded)
            digests[spec.name].update(np.ascontiguousarray(x).tobytes())
            digests[spec.name].update(y.tobytes())
            for name in spec.feature_names:
                missing[spec.name][name] += int(fit[name].isna().sum())
        labels.append(y)
    if not labels:
        raise ValueError('该拟合截止之前无已成熟训练标签')
    matrices = {name: np.concatenate(parts) for name, parts in arrays.items()}
    y = np.concatenate(labels)
    progress(dict(quarter=scheduled['quarter'], fit_cutoff=scheduled['fit_cutoff'], supervised=len(y)))
    return matrices, y, dict(supervised=len(y), supervised_keys_sha256=keys.hexdigest(),
        matrix_sha256={name: h.hexdigest() for name, h in digests.items()},
        missing={name: dict(v) for name, v in missing.items()}, by_month=monthly, mart_rows_read=scan_rows)


def run_scheduled(bundle, registration, audit_ref, *, progress=print, peak_memory=lambda: None):
    import xgboost as xgb
    import scipy
    started = time.monotonic()
    plan = bundle.plan
    validate_fixed_quarterly_study(plan, bundle.baseline)
    versions = dict(python=platform.python_version(), numpy=np.__version__, pandas=pd.__version__,
        duckdb=duckdb.__version__, xgboost=xgb.__version__, scipy=scipy.__version__)
    if versions != bundle.baseline['versions']:
        raise ValueError('研究依赖与原冻结环境不一致')
    registered = bundle.reader.json(registration)
    schedule = resolve_schedule(plan, bundle.calendar, bundle.data_days)
    if bundle.reader.json(registered['resolved_schedule']) != schedule:
        raise ValueError('模型更新时间与预注册日程不同')
    if audit_ref is None:
        raise ValueError('需要首次拟合范围的预先特征审计')
    audit = bundle.reader.json(audit_ref)
    if (audit.get('kind') != 'price_volume_training_feature_audit_v1'
            or audit.get('status') != 'complete' or audit.get('plan_hash') != plan.plan_hash):
        raise ValueError('特征审计未通过或不是本方案')
    feature_parts, refs = {}, []
    for period in bundle.selected_periods:
        ref, part = feature_partition(bundle, period)
        refs.append(ref)
        feature_parts[period] = part
    if refs != audit['features']:
        raise ValueError('复用特征与先验审计不同')
    for ref in plan.references['legacy_experiments']:
        read_experiment(bundle.settings, ref, reader=bundle.reader)
    read_reference(bundle.settings, plan.references['reference_dataset'], reader=bundle.reader)
    implementation = implementation_record(SCHEDULED_FILES)
    directory = new_experiment_directory(bundle, 'four_cells')
    outputs = {}
    def save(name, frame):
        path = directory/(name+'.parquet')
        path.parent.mkdir(parents=True, exist_ok=True)
        parquet_new(frame, path)
        outputs[name+'.parquet'] = file_reference(bundle.settings, path)
    def save_json(name, value):
        path = directory/(name+'.json')
        path.parent.mkdir(parents=True, exist_ok=True)
        json_new(path, json_values(value))
        outputs[name+'.json'] = file_reference(bundle.settings, path)
    # 实际执行内容归档，不能将未提交修改冒充HEAD；之后不得运行中改写。
    for name, digest in implementation['files_sha256'].items():
        source = Path(__file__).with_name(name)
        path = directory/'executed_source'/name
        path.parent.mkdir(exist_ok=True)
        with path.open('xb') as f:
            f.write(source.read_bytes())
        if sha256(path) != digest:
            raise ValueError('执行源码归档冲突')
        outputs['executed_source/'+name] = file_reference(bundle.settings, path)
    save_json('run_started', dict(started_at=now_utc(), registration=registration, resolved_schedule=schedule))
    cells = [m.name+'_'+policy for m in plan.models for policy in plan.training_schedule['policies']]
    results = {cell: {k: [] for k in ('daily_metrics','tie_audit','selections','rank_tails','label_missing')} for cell in cells}
    pool_hashes = {cell: hashlib.sha256() for cell in cells}
    row_counts = defaultdict(int)
    assignments, model_records, coverage = [], [], []
    models = {}
    training_scan = prediction_scan = first_segment_rows = 0
    fitted_seconds = 0.
    try:
        with duckdb.connect(config={'threads': 4, 'memory_limit': '1024MB', 'temp_directory': ''}) as con:
            con.execute("SET TimeZone='Asia/Shanghai'")
            for slot in schedule:
                index = slot['version_index']
                matrices, target, fit_info = prepare_fit(con, bundle, feature_parts, slot, progress)
                if index == 0 and fit_info['supervised'] != audit['training']['realized_vol_20']['supervised']:
                    raise ValueError('首次成熟监督样本数量与预注册特征审计不一致')
                training_scan += fit_info['mart_rows_read']
                for spec in plan.models:
                    actual_start = now_utc()
                    model, repeated, raw, seconds = fit_named_model(plan, spec, matrices.pop(spec.name), target)
                    fitted_seconds += seconds
                    version_id = f'{spec.name}-fit-{index:03d}'
                    path = directory/'models'/(version_id+'.ubj')
                    path.parent.mkdir(exist_ok=True)
                    with path.open('xb') as f:
                        f.write(raw)
                    model_ref = file_reference(bundle.settings, path)
                    outputs['models/'+path.name] = model_ref
                    models[(spec.name, index)] = (model, repeated)
                    windows = [dict(policy='expanding_quarterly', valid_from=slot['prediction_valid_from'], valid_to=slot['prediction_valid_to'])]
                    if index == 0:
                        windows.append(dict(policy='static', valid_from=slot['prediction_valid_from'], valid_to=schedule[-1]['prediction_valid_to']))
                    model_records.append(dict(model_version=version_id, feature_model=spec.name, feature_names=list(spec.feature_names),
                        **slot, prediction_windows=windows, actual_fit_started_at=actual_start, actual_fit_completed_at=now_utc(),
                        actual_time_zone='UTC', historical_time_zone='Asia/Shanghai', maturity_condition=plan.training_schedule['maturity'],
                        supervised_rows=fit_info['supervised'], supervised_keys_sha256=fit_info['supervised_keys_sha256'],
                        training_matrix_sha256=fit_info['matrix_sha256'][spec.name], training_missing=fit_info['missing'][spec.name],
                        sample_counts_by_month=fit_info['by_month'], model=model_ref, configuration_hash=plan.plan_hash,
                        parameters=plan.training['parameters'], rounds=plan.training['rounds'], fit_seconds=seconds,
                        source_bundle_sha256=implementation['source_bundle_sha256'], repeat_fit_bytes_exact=True))
                    progress(dict(model_version=version_id, fit_seconds=seconds, model_sha256=model_ref['sha256']))
                del matrices, target
                first_signal = pd.Timestamp(slot['signal_date'])
                last_entry = pd.Timestamp(slot['last_entry_date'])
                last_signal = bundle.calendar[bundle.calendar.get_loc(last_entry)-1]
                for period in pd.period_range(first_signal, last_signal, freq='M').astype(str):
                    raw_frame = read_month(con, bundle, period, feature_parts[period])
                    prediction_scan += len(raw_frame)
                    active = raw_frame.loc[raw_frame.earliest_decision_at.ge(pd.Timestamp(slot['prediction_valid_from']))
                        & raw_frame.earliest_decision_at.lt(pd.Timestamp(slot['prediction_valid_to']))].copy()
                    for day, group in active.groupby('trade_date'):
                        coverage.append(dict(trade_date=day, quarter=slot['quarter'], mart_rows=len(group),
                            candidates=int(group.scorable.sum()), label_unobserved=int((group.scorable & ~group.observed).sum())))
                    frame = active.loc[active.scorable].copy()
                    if frame.empty:
                        continue
                    if not frame.stage.eq('diagnostic').all():
                        raise ValueError('预测池不在预定历史诊断区间')
                    for spec in plan.models:
                        matrix, _ = named_matrix(frame, spec)
                        policy_scores = {}
                        for policy in plan.training_schedule['policies']:
                            cell = spec.name+'_'+policy
                            chosen = model_index_for_decisions(frame.earliest_decision_at, schedule, policy)
                            wanted = index if policy == 'expanding_quarterly' else 0
                            if not chosen.eq(wanted).all():
                                raise ValueError('季度预测使用了错误模型')
                            model, repeated = models[(spec.name, wanted)]
                            scored = frame.copy()
                            scored['score'] = model.inplace_predict(matrix)
                            if not np.array_equal(scored.score.to_numpy(), repeated.inplace_predict(matrix)):
                                raise ValueError('重复拟合的全池预测不同')
                            policy_scores[policy] = scored.score.to_numpy()
                            scored['model_version'] = f'{spec.name}-fit-{wanted:03d}'
                            save(cell+'/predictions_'+slot['quarter']+'_'+period,
                                scored[['stock_code','trade_date','security_id','stage','score','model_version','earliest_decision_at']])
                            row_counts[cell] += len(scored)
                            pool_hashes[cell].update(key_bytes(scored))
                            generated_at = now_utc()
                            for day, group in scored.groupby('trade_date', sort=True):
                                values = evaluate_prediction_day(group, cell, plan.backtest)
                                for key, value in zip(results[cell], values):
                                    results[cell][key].append(pd.DataFrame([value]) if isinstance(value, dict) else value)
                                assignments.append(dict(cell=cell, signal_date=day, entry_at=group.earliest_decision_at.iloc[0],
                                    model_version=group.model_version.iloc[0], fit_cutoff=schedule[wanted]['fit_cutoff'],
                                    actual_predictions_generated_at=generated_at, record_mode='historical_replay',
                                    candidates=len(group), keys_sha256=hashlib.sha256(key_bytes(group)).hexdigest()))
                        if index == 0:
                            if not np.array_equal(policy_scores['static'], policy_scores['expanding_quarterly']):
                                raise ValueError('首段静态/季度模型分数不是精确相同')
                            first_segment_rows += len(frame)
                    progress(dict(prediction_quarter=slot['quarter'], month=period, candidates=len(frame)))
        digest_values = {cell: h.hexdigest() for cell, h in pool_hashes.items()}
        if len(set(digest_values.values())) != 1 or len(set(row_counts.values())) != 1:
            raise ValueError('四格候选数量或有序业务键不同')
        assignments = pd.DataFrame(assignments)
        if assignments.duplicated(['cell','signal_date']).any():
            raise ValueError('一日存在重复模型分配')
        expected_days = sum(s['market_days'] for s in schedule)
        if not assignments.groupby('cell').size().eq(expected_days).all() or len(assignments) != len(cells)*expected_days:
            raise ValueError('四格预测日期存在缺口')
        save('model_assignments', assignments)
        save('candidate_coverage', pd.DataFrame(coverage))
        save_json('model_versions', model_records)
        portfolios, prediction_reports = {}, {}
        for cell in cells:
            tables = {key: pd.concat(parts, ignore_index=True) for key, parts in results[cell].items()}
            for name, frame in tables.items():
                save(cell+'/'+name, frame)
            prediction_reports[cell] = prediction_summaries(tables['daily_metrics'], tables['rank_tails'])
            portfolio = run_continuous_portfolio(bundle, cell, tables['selections'],
                lambda name, frame: save(cell+'/'+name, frame), progress=progress)
            portfolios[cell] = dict(metrics=portfolio['metrics'], reconciliation=portfolio['errors'],
                independent=portfolio['independent'], read_scope=portfolio['scope'])
            progress(dict(continuous_account_completed=cell, phases=len(portfolio['metrics'])))
        save_json('prediction_summaries', prediction_reports)
        if implementation_record(SCHEDULED_FILES)['files_sha256'] != implementation['files_sha256']:
            raise ValueError('运行期间计算源码变化，禁止发布')
        bundle.check_protection()
        summary = {cell: dict(prediction_rows=row_counts[cell], candidate_keys_sha256=digest_values[cell],
            median_return=float(pd.DataFrame(portfolios[cell]['metrics']).total_return.median()),
            main_phase_return=float(portfolios[cell]['metrics'][0]['total_return'])) for cell in cells}
        report = dict(schema_version=2, kind='scheduled_experiment_v1', status='complete', research_ready=False,
            experiment_id=directory.name, configuration=plan.record(), plan_hash=plan.plan_hash, registration=registration,
            feature_audit=audit_ref, feature_partitions=refs, schedule=schedule, cells=cells, model_versions=model_records,
            summary=summary, portfolios=portfolios, outputs=outputs, implementation=implementation, versions=versions,
            protection=bundle.protection_record(), backtest_contract=plan.backtest.record(),
            validation=dict(first_model_shared=True, first_segment_predictions_exact=True,
                first_segment_rows_checked_both_features=first_segment_rows, repeat_fit_model_and_prediction_exact=True,
                common_candidate_keys=True, unique_daily_model=True, continuous_global_phases=list(plan.phases)),
            resources=dict(elapsed_seconds=time.monotonic()-started, fit_seconds=fitted_seconds,
                peak_working_set_bytes=peak_memory(), unique_models=len(model_records), actual_fit_calls=len(model_records)*2,
                mart_rows_read=dict(training=training_scan, prediction=prediction_scan),
                input_files=len(bundle.reader.inputs), input_file_bytes=sum(p.stat().st_size for p in bundle.reader.inputs),
                output_bytes=sum((bundle.settings.warehouse/r['path']).stat().st_size for r in outputs.values())),
            completed_at=now_utc(), known_limits=['Previously inspected historical period, not a new blind test.',
                'Historical fit/feature arrival clocks are explicit assumptions; actual execution timestamps are current.',
                'Daily quote capacity, actual share entitlements and delisting recovery remain unverified.',
                '2026Q4 is partial; dependent phases and overlapping labels are not independent trials.'])
        json_new(directory/'experiment.json', json_values(report))
        return dict(experiment=file_reference(bundle.settings, directory/'experiment.json'), summary=summary)
    except BaseException as exc:
        json_new(directory/'failure.json', dict(status='failed_not_published', error_type=type(exc).__name__, at=now_utc()))
        raise
