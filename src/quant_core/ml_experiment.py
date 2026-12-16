"""固定配置的20日开盘价格收益预测及同样本动量对照。"""
import hashlib
import platform
from pathlib import Path
import tempfile
import time

import duckdb
import numpy as np
import pandas as pd

from .config import within_root
from .infra.artifacts import json_new
from .infra.parquet import parquet_new
from .infra.hashing import sha256
from .infra.artifacts import file_reference, read_json_reference
from .ml_mart import POLICY, audit_month, read_partition, verified_inputs
from .open_returns import FEATURES, experiment_masks, experiment_spec
from .open_returns_storage import query_open_mart

TARGET = 'label_open_post_20'
MATURITY = 'label_open_post_available_at_20'
BOUNDARIES = ('2021-01-01', '2024-01-01', '2025-01-01', '2026-11-01')
PARAMETERS = {'objective': 'reg:squarederror', 'tree_method': 'hist', 'device': 'cpu', 'max_depth': 3,
              'eta': 0.05, 'min_child_weight': 100, 'subsample': 1., 'colsample_bytree': 1.,
              'seed': 20261103, 'nthread': 4, 'max_bin': 128}
ROUNDS = 120


def classify(frame, boundaries):
    """先确定预测分母，再从同一分母中划定可用监督样本。"""
    decision = frame.earliest_decision_at
    stage = pd.Series('outside', index=frame.index)
    mature = pd.Series(False, index=frame.index)
    for name, start, end in zip(('train', 'validation', 'test'), boundaries, boundaries[1:]):
        inside = decision.ge(start) & decision.lt(end)
        stage.loc[inside] = name
        mature.loc[inside] = frame.loc[inside, MATURITY].lt(end)
    score = frame.entry_candidate & frame.features_valid & frame.feature_available_at.lt(decision)
    valid = frame.label_open_post_valid_20 & frame[TARGET].notna()
    conditions = [mask.to_numpy(dtype=bool) for mask in (~frame.entry_candidate, ~frame.features_valid, ~score, ~valid, ~mature)]
    reason = np.select(conditions,
                       ['entry_excluded', 'feature_missing', 'feature_time_unavailable', 'label_missing', 'immature_at_cutoff'],
                       default='supervised')
    return stage, score, valid & mature, pd.Series(reason, index=frame.index)


def evaluate_day(frame):
    """先对所有可预测股票分组，随后报告各组实际可观察标签及删失。"""
    result = {'candidates': len(frame), 'labels_observed': int(frame.observed.sum())}
    result['environment'] = 'nonnegative_median_mom20' if frame.mom_20.median() >= 0 else 'negative_median_mom20'
    for name in ('xgb', 'momentum'):
        ranked = frame.sort_values([name, 'stock_code'], ascending=[False, True]).copy()
        ranked['bucket'] = np.arange(len(ranked)) * 5 // len(ranked)
        observed = ranked.loc[ranked.observed]
        for key, use_rank in (('ic', False), ('rank_ic', True)):
            values = observed[[name, TARGET]]
            if use_rank:
                values = values.rank(method='average')
            result[f'{name}_{key}'] = (float(values[name].corr(values[TARGET]))
                if len(values) >= 3 and values[name].nunique() > 1 and values[TARGET].nunique() > 1 else None)
        for bucket in range(5):
            part = ranked.loc[ranked.bucket.eq(bucket)]
            known = part.loc[part.observed, TARGET]
            result[f'{name}_q{bucket + 1}_selected'] = len(part)
            result[f'{name}_q{bucket + 1}_observed'] = len(known)
            result[f'{name}_q{bucket + 1}_return'] = float(known.mean()) if len(known) else None
        top = ranked.head(4)
        result[f'{name}_top4_selected'] = len(top)
        result[f'{name}_top4_observed'] = int(top.observed.sum())
    return result


def summarize_days(days):
    result = {'days': len(days), 'candidates': int(days.candidates.sum()), 'observed': int(days.labels_observed.sum()),
              'daily_candidate_min': int(days.candidates.min()), 'daily_candidate_median': float(days.candidates.median()),
              'daily_candidate_max': int(days.candidates.max())}
    for name in ('xgb', 'momentum'):
        metrics = {}
        for key in ('ic', 'rank_ic'):
            values = days[f'{name}_{key}'].dropna()
            metrics[key] = {'days': len(values), 'mean': float(values.mean()) if len(values) else None,
                'sd': float(values.std()) if len(values) > 1 else None, 'positive_rate': float(values.gt(0).mean()) if len(values) else None}
        for key in ('q1', 'q2', 'q3', 'q4', 'q5', 'top4'):
            prefix = f'{name}_{key}'
            metrics[key] = {'selected': int(days[prefix+'_selected'].sum()), 'observed': int(days[prefix+'_observed'].sum())}
            if key != 'top4':
                values = days[prefix+'_return'].dropna()
                metrics[key]['daily_equal_weight_mean'] = float(values.mean()) if len(values) else None
                metrics[key]['observed_days'] = len(values)
        spread = (days[f'{name}_q1_return'] - days[f'{name}_q5_return']).dropna()
        metrics['high_minus_low'] = float(spread.mean()) if len(spread) else None
        result[name] = metrics
    for key in ('ic', 'rank_ic'):
        diff = (days[f'xgb_{key}'] - days[f'momentum_{key}']).dropna()
        result['paired_'+key] = {'days': len(diff), 'mean_difference': float(diff.mean()) if len(diff) else None}
    return result


def run_baseline(settings, acceptance):
    import scipy
    import xgboost as xgb

    started = time.monotonic()
    source_report, periods, _, calendar = verified_inputs(settings, acceptance)
    root = within_root(settings.mart, f"candidate/{POLICY}/{acceptance['sha256']}")
    manifests = [file_reference(settings, root / f'{p}.json') for p in periods]
    partitions = [read_partition(settings, ref) for ref in manifests]
    if any(m['period'] != p or m['acceptance'] != acceptance for p, (m, _) in zip(periods, partitions)):
        raise ValueError('训练分区与历史版本不符')
    spec = experiment_spec(horizon=20, horizons=(5, 10, 20), feature_version=acceptance['sha256'],
        train_start=BOUNDARIES[0], validation_start=BOUNDARIES[1], test_start=BOUNDARIES[2], test_end=BOUNDARIES[3],
        model_parameters=PARAMETERS)
    boundaries = [pd.Timestamp(spec[k]) for k in ('train_start', 'validation_start', 'test_start', 'test_end')]
    stages = ('train', 'validation', 'test', 'outside')
    exclusions = {stage: {} for stage in stages}
    by_month = {}
    representative_replay = {}
    daily_coverage = []
    arrays = []
    row_count = sum(m['rows'] for m, _ in partitions)
    if row_count != source_report['total_security_days']:
        raise ValueError('机器学习分区总数与历史分母不符')
    all_eligible = sum(m['labels']['20']['model_eligible_rows'] for m, _ in partitions)

    def read(con, path, columns='*'):
        return con.execute(f'SELECT {columns} FROM read_parquet(?)', [str(path)]).fetchdf()

    with duckdb.connect() as con:
        con.execute("SET TimeZone='Asia/Shanghai'")
        for summary, path in partitions:
            frame = read(con, path)
            audit_month(frame, calendar)
            if len(frame) != summary['rows'] or set(frame.trade_date.dt.strftime('%Y-%m')) != {summary['period']}:
                raise ValueError('实际分区行数或月份不符')
            old_ref = source_report['representative_marts'].get(summary['period'])
            if old_ref:
                old_selection = read_json_reference(settings, old_ref)['open_selection']
                cols = ['stock_code', 'trade_date', 'entry_candidate', *FEATURES,
                        'label_open_post_5', 'label_open_post_10', TARGET]
                old = query_open_mart(settings, old_selection,
                    f"SELECT {', '.join(cols)} FROM open_mart.dataset ORDER BY stock_code, trade_date")
                actual = frame[cols].sort_values(['stock_code', 'trade_date']).reset_index(drop=True)
                pd.testing.assert_frame_equal(actual, old, check_dtype=False, check_exact=True)
                representative_replay[summary['period']] = len(actual)
            stage, score, observed, reason = classify(frame, boundaries)
            masks = experiment_masks(frame, spec)
            for name, mask in masks.items():
                if not np.array_equal(mask.to_numpy(dtype=bool), (stage.eq(name) & reason.eq('supervised')).to_numpy()):
                    raise ValueError(f'{name} 成熟时间切分与现有收益契约不符')
            counts_by_date = pd.DataFrame({'trade_date': frame.trade_date, 'stage': stage, 'rows': 1,
                'entry': frame.entry_candidate, 'scorable': score,
                'missing_label': score & ~frame.label_open_post_valid_20,
                'purged_label': score & reason.eq('immature_at_cutoff'),
                'supervised': reason.eq('supervised') & stage.ne('outside')})
            daily_coverage.append(counts_by_date.groupby(['trade_date', 'stage'], as_index=False).sum())
            month_counts = {}
            for name in stages:
                mask = stage.eq(name)
                counts = reason.loc[mask].value_counts().astype(int).to_dict()
                month_counts[name] = counts
                for key, count in counts.items():
                    exclusions[name][key] = exclusions[name].get(key, 0) + count
            by_month[summary['period']] = month_counts
            fit = masks['train']
            if fit.any():
                arrays.append(frame.loc[fit, [*FEATURES, TARGET]].to_numpy(dtype=np.float32))
        if sum(sum(d.values()) for d in exclusions.values()) != row_count:
            raise ValueError('切分候选总数未对账')
        values = np.concatenate(arrays)
        arrays.clear()
        matrix = xgb.QuantileDMatrix(values[:, :3], label=values[:, 3], feature_names=list(FEATURES),
                                    max_bin=PARAMETERS['max_bin'], nthread=PARAMETERS['nthread'])
        fit_start = time.monotonic()
        model = xgb.train(PARAMETERS, matrix, num_boost_round=ROUNDS)
        fit_seconds = time.monotonic() - fit_start
        again = xgb.train(PARAMETERS, matrix, num_boost_round=ROUNDS)
        model_bytes = bytes(model.save_raw(raw_format='ubj'))
        if model_bytes != bytes(again.save_raw(raw_format='ubj')):
            raise ValueError('相同训练输入与配置产生不同模型字节')
        del matrix, values
        daily = []
        projection = ', '.join(['stock_code', 'trade_date', *FEATURES, TARGET, MATURITY,
            'earliest_decision_at', 'feature_available_at', 'entry_candidate', 'features_valid', 'label_open_post_valid_20'])
        for summary, path in partitions:
            if summary['period'] < '2023-12':
                continue
            frame = read(con, path, projection)
            stage, score, observed, _ = classify(frame, boundaries)
            frame['stage'], frame['observed'] = stage, observed
            eval_frame = frame.loc[score & stage.isin(('validation', 'test'))].copy()
            if eval_frame.empty:
                continue
            inp = eval_frame[list(FEATURES)].to_numpy(dtype=np.float32)
            eval_frame['xgb'] = model.inplace_predict(inp)
            if not np.array_equal(eval_frame.xgb.to_numpy(), again.inplace_predict(inp)):
                raise ValueError('相同模型复训预测不一致')
            eval_frame['momentum'] = eval_frame.mom_20
            for (name, day), group in eval_frame.groupby(['stage', 'trade_date'], sort=True):
                metrics = evaluate_day(group)
                daily.append({'stage': name, 'trade_date': day, 'decision_year': group.earliest_decision_at.iloc[0].year, **metrics})

    days = pd.DataFrame(daily).sort_values('trade_date').reset_index(drop=True)
    test = days.loc[days.stage.eq('test')].copy()
    # 固定21个市场日起点间隔。报告所有相位对重叠敏感性，避免挑选表现最好的一组。
    position = calendar.get_indexer(pd.DatetimeIndex(test.trade_date))
    phases = {str(k): summarize_days(part) for k in range(21) if len(part := test.loc[position % 21 == k])}
    metrics = {name: summarize_days(group) for name, group in days.groupby('stage')}
    for name in ('validation', 'test'):
        if metrics[name]['observed'] != exclusions[name]['supervised']:
            raise ValueError('预测评估与监督样本数不一致')
    root = within_root(settings.warehouse, 'models/xgb_open20_baseline')
    root.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='run-', dir=root))
    with (directory / 'model.ubj').open('xb') as out:
        out.write(model_bytes)
    parquet_new(days, directory / 'daily_metrics.parquet')
    coverage_path = directory / 'daily_coverage.parquet'
    parquet_new(pd.concat(daily_coverage, ignore_index=True), coverage_path)
    report = {'kind': 'xgb_open20_baseline_v1', 'acceptance': acceptance, 'partitions': manifests, 'spec': spec,
        'num_boost_round': ROUNDS, 'baseline': 'mom_20 descending', 'candidate_rows': row_count,
        'full_history_model_eligible': all_eligible, 'exclusions': exclusions, 'by_month': by_month,
        'representative_replay': representative_replay,
        'metrics': metrics, 'test_years': {str(y): summarize_days(g) for y, g in test.groupby('decision_year')},
        'test_environments': {k: summarize_days(g) for k, g in test.groupby('environment')},
        'test_nonoverlap_phases': phases, 'fit_seconds': fit_seconds, 'elapsed_seconds': time.monotonic() - started,
        'repeat_model_and_predictions_exact': True, 'model_sha256': hashlib.sha256(model_bytes).hexdigest(),
        'daily_metrics_sha256': sha256(directory / 'daily_metrics.parquet'),
        'daily_coverage_sha256': sha256(coverage_path), 'research_ready': False,
        'implementation_sha256': {name: sha256(Path(__file__).with_name(name)) for name in
                                  ('ml_mart.py', 'ml_experiment.py', 'cross_month.py', 'open_returns.py', 'return_identity.py')},
        'versions': {'python': platform.python_version(), 'numpy': np.__version__, 'pandas': pd.__version__,
                     'duckdb': duckdb.__version__, 'xgboost': xgb.__version__, 'scipy': scipy.__version__}}
    json_new(directory / 'experiment.json', report)
    return {'experiment': str(directory / 'experiment.json'), 'candidate_rows': row_count,
            'full_history_model_eligible': all_eligible, 'fit_seconds': fit_seconds,
            'elapsed_seconds': report['elapsed_seconds'], 'supervised': {s: exclusions[s].get('supervised', 0) for s in stages}}
