"""复核冻结模型、完整排序和后复权经济收益情景。"""
from dataclasses import asdict
import json
from pathlib import Path
import tempfile
import time

import duckdb
import numpy as np
import pandas as pd

from .config import within_root
from .lake import json_new, parquet_new, sha256
from .market_month import file_reference, read_json_reference
from .ml_experiment import BOUNDARIES, MATURITY, PARAMETERS, ROUNDS, TARGET, classify
from .ml_mart import audit_month, read_partition, verified_inputs
from .open_returns import FEATURES, experiment_masks
from .post_open_core import read_open_core
from .research_dataset import KEY
from .top4_portfolio import CYCLE, HOLD, INITIAL, SCENARIOS, portfolio_metrics, simulate

STRATEGIES = ('xgb', 'momentum', 'reversal', 'equal_momentum', 'equal_weight4')
STATUS = 'label_open_post_status_20'


def rank_day(group):
    """所有股票先完成排名。可观察性只用于随后计算的评价。"""
    group = group.copy()
    group['momentum'] = group.mom_20
    group['reversal'] = -group.mom_20
    group['equal_momentum'] = group[list(FEATURES)].rank(pct=True).mean(axis=1)
    # 每日预定的无信号等权四股抽样，同一候选池与执行规则。
    group['equal_weight4'] = pd.util.hash_pandas_object(
        group[['trade_date', 'stock_code']].assign(seed='equal_weight4_v1'), index=False)
    result = dict(candidates=len(group), labels_observed=int(group.observed.sum()),
        environment='nonnegative_median_mom20' if group.mom_20.median() >= 0 else 'negative_median_mom20',
        universe_observed_return=group.loc[group.observed, TARGET].mean())
    picks = []
    for name in STRATEGIES:
        ordered = group.sort_values([name, 'stock_code'], ascending=[False, True])
        group.loc[ordered.index, f'{name}_rank'] = np.arange(1, len(group) + 1)
        observed = ordered.loc[ordered.observed, [name, TARGET]]
        for key in ('ic', 'rank_ic'):
            values = observed.rank(method='average') if key == 'rank_ic' else observed
            result[f'{name}_{key}'] = (values[name].corr(values[TARGET])
                if name != 'equal_weight4' and len(values) >= 3
                and values[name].nunique() > 1 and values[TARGET].nunique() > 1 else np.nan)
        buckets = np.arange(len(group)) * 5 // len(group)
        for b in range(5):
            part = ordered.iloc[buckets == b]
            known = part.loc[part.observed, TARGET]
            result.update({f'{name}_q{b+1}_selected': len(part), f'{name}_q{b+1}_observed': len(known),
                f'{name}_q{b+1}_return': known.mean()})
        top = ordered.head(4)
        result.update({f'{name}_top4_selected': len(top), f'{name}_top4_observed': int(top.observed.sum()),
                       f'{name}_top4_return': top.loc[top.observed, TARGET].mean()})
        picks.append(top[['stage', 'trade_date', 'stock_code', 'security_id', STATUS, 'observed', TARGET,
            'label_open_post_entry_date', 'label_open_post_exit_date_20']].assign(
                strategy=name, rank=np.arange(1, len(top)+1)))
    return group.astype({f'{name}_rank': 'int32' for name in STRATEGIES}), result, pd.concat(picks, ignore_index=True)


def prediction_summary(days):
    result = dict(days=len(days), observed_days=int(days.labels_observed.gt(0).sum()),
        candidates=int(days.candidates.sum()), labels=int(days.labels_observed.sum()),
        daily_candidates=[int(days.candidates.min()), float(days.candidates.median()), int(days.candidates.max())],
        universe_observed_return=days.universe_observed_return.mean())
    for name in STRATEGIES:
        stats = {}
        for key in ('ic', 'rank_ic'):
            v = days[f'{name}_{key}'].dropna()
            stats[key] = dict(mean=v.mean(), sd=v.std(), positive_rate=v.gt(0).mean(), days=len(v))
        stats['quintiles'] = [days[f'{name}_q{i}_return'].mean() for i in range(1, 6)]
        stats['spread'] = (days[f'{name}_q1_return']-days[f'{name}_q5_return']).mean()
        covered = days.loc[days.labels_observed.gt(0)]
        stats['top4'] = dict(return_mean=covered[f'{name}_top4_return'].mean(),
            selected=int(covered[f'{name}_top4_selected'].sum()), observed=int(covered[f'{name}_top4_observed'].sum()))
        result[name] = stats
    return result


def paired_uncertainty(test, calendar):
    # 每日先横截面聚合，再对同日差值做相邻交易日区块抽样。
    positions = calendar.get_indexer(test.trade_date)
    output = {}
    for key in ('ic', 'rank_ic', 'top4_return'):
        diff = (test[f'xgb_{key}'] - test[f'reversal_{key}']).to_numpy()
        output[key] = dict(mean=float(np.nanmean(diff)), days=int(np.isfinite(diff).sum()), phases=[
            float(np.nanmean(diff[positions % CYCLE == phase])) for phase in range(CYCLE)])
        for width in (21, 42):
            rng = np.random.default_rng(20261103)
            starts = rng.integers(0, len(diff) - width + 1, size=(4000, int(np.ceil(len(diff)/width))))
            indices = (starts[..., None] + np.arange(width)).reshape(len(starts), -1)[:, :len(diff)]
            output[key][f'block_{width}_ci95'] = np.quantile(np.nanmean(diff[indices], axis=1), [.025, .975]).tolist()
    return output


def replay_scores(settings, baseline, directory, calendar, model):
    paths = [read_partition(settings, ref) for ref in baseline['partitions']]
    if len(paths) != 70 or [m['period'] for m, _ in paths] != list(pd.period_range('2021-01', '2026-10', freq='M').astype(str)):
        raise ValueError('预测输入须为连续70个月')
    boundaries = [pd.Timestamp(d, tz='Asia/Shanghai') for d in BOUNDARIES]
    daily, top, keys, exclusions = [], [], {}, {}
    with duckdb.connect() as con:
        con.execute("SET TimeZone='Asia/Shanghai'")
        for summary, path in paths:
            if summary['acceptance'] != baseline['acceptance']:
                raise ValueError('分区来自其他历史版本')
            frame = con.execute('SELECT * FROM read_parquet(?)', [str(path)]).fetchdf()
            audit_month(frame, calendar)
            stage, score, observed, reason = classify(frame, boundaries)
            for name, mask in experiment_masks(frame, baseline['spec']).items():
                if not (mask == (stage.eq(name) & reason.eq('supervised'))).all():
                    raise ValueError('切分和成熟时间不符')
            for (name, why), n in pd.DataFrame(dict(stage=stage, reason=reason)).value_counts().items():
                counts = exclusions.setdefault(name, {})
                counts[why] = counts.get(why, 0) + int(n)
            if summary['period'] >= '2024-12':
                keys[summary['period']] = frame[KEY+['security_id']].copy()
            select = score & stage.isin(('validation', 'test'))
            if not select.any():
                continue
            names = ['stock_code', 'security_id', 'trade_date', *FEATURES, TARGET, STATUS, MATURITY,
                     'label_open_post_entry_date', 'label_open_post_exit_date_20']
            scored = frame.loc[select, names].assign(stage=stage[select], observed=observed[select])
            scored['xgb'] = model.inplace_predict(scored[list(FEATURES)].to_numpy(dtype=np.float32))
            ranked = []
            for (name, day), group in scored.groupby(['stage', 'trade_date'], sort=True):
                ranking, stats, picks = rank_day(group)
                ranked.append(ranking)
                daily.append(dict(stage=name, trade_date=day, decision_year=int(group.label_open_post_entry_date.iloc[0].year), **stats))
                top.append(picks)
            parquet_new(pd.concat(ranked, ignore_index=True), directory / f"rank_{summary['period']}.parquet")
    if exclusions != baseline['exclusions']:
        raise ValueError('原实验切分行数未复现')
    return pd.DataFrame(daily).sort_values('trade_date').reset_index(drop=True), pd.concat(top, ignore_index=True), keys


def execution_bars(settings, monthly, keys, selected, progress):
    bars, delisted = {}, {}
    for period, ids in keys.items():
        item = monthly[period]
        tables, open_report, quality = read_open_core(settings, item['open_selection'])
        if open_report['base_core'] != item['base_core'] or not open_report['coverage_complete']:
            raise ValueError('回测Core版本或覆盖不符')
        merged = ids.loc[ids.security_id.isin(selected)]
        for name, columns in {
            'universe': ['identity_warning'],
            'daily_prices': ['open', 'close', 'limit_up', 'limit_down', 'trade_status_native', 'volume_shares'],
            'status_daily': ['is_st', 'is_suspended'],
            'post_open': ['open_post', 'close_post', 'open_post_verified'],
        }.items():
            merged = merged.merge(tables[name][KEY+columns], on=KEY, how='left', validate='one_to_one', indicator=True)
            if not merged.pop('_merge').eq('both').all():
                raise ValueError(f'{period} {name} 与Mart稳定身份键不符')
        merged['trade_status_native'] = merged.trade_status_native.astype(str)
        for date, frame in merged.groupby('trade_date'):
            bars[date] = {row.security_id: row for row in frame.itertuples(index=False)}
        facts = []
        for field in ('pool_review', 'lifecycle_addendum'):
            if quality.get(field):
                facts.extend((f['stock_code'], f['date']) for f in read_json_reference(settings, quality[field]).get('facts_used', [])
                             if f['kind'] == 'delisted')
        facts.extend((f['stock_code'], f['known_delisting_date']) for f in quality.get('known_later_delisted_coverage', []))
        code_to_id = dict(ids[['stock_code', 'security_id']].drop_duplicates().itertuples(index=False, name=None))
        for code, date in facts:
            identity = code_to_id.get(code, code)
            if identity in delisted and delisted[identity] != pd.Timestamp(date):
                raise ValueError('已核实摘牌日冲突')
            delisted[identity] = pd.Timestamp(date)
        progress({'execution_core': period, 'selected_security_days': len(merged)})
    return bars, delisted


def portfolio_replay(calendar, top, bars, delisted, directory):
    prior = calendar[calendar < BOUNDARIES[2]][-1]
    days = calendar[(calendar >= BOUNDARIES[2]) & (calendar < BOUNDARIES[3])]
    result, nav_frames, action_frames, position_frames = {}, [], [], []
    for name, picks in top.groupby('strategy'):
        signals = {}
        for day, group in picks.groupby('trade_date'):
            signals[day] = []
            for row in group.itertuples(index=False):
                bar = bars.get(day, {}).get(row.security_id)
                if not bar or bar.stock_code != row.stock_code:
                    raise ValueError('信号日稳定身份或当日交易代码冲突')
                signals[day].append((row.rank, row.security_id, row.stock_code, bar.close))
        result[name] = {}
        for scenario in SCENARIOS:
            phases = []
            for phase in range(CYCLE):
                nav, actions, positions = simulate(days, prior, bars, signals, name, phase, scenario, delisted)
                stats = portfolio_metrics(nav, actions, INITIAL)
                before_cost = portfolio_metrics(nav.assign(equity=nav.same_fills_before_cost), actions, INITIAL)
                stats['same_fills_before_cost'] = {k: before_cost[k] for k in
                    ('total_return', 'annualized_return', 'max_drawdown', 'sharpe')}
                stats['by_year'] = {}
                for year, part in nav.groupby(nav.date.dt.year):
                    stage_actions = actions.loc[actions.date.dt.year.eq(year)]
                    start = INITIAL if part.index[0] == 0 else nav.equity.iloc[part.index[0]-1]
                    stats['by_year'][str(year)] = portfolio_metrics(part, stage_actions, start)
                phases.append(stats)
                nav_frames.append(nav)
                action_frames.append(actions)
                position_frames.append(positions)
            result[name][scenario] = phases
    for name, frames in [('nav', nav_frames), ('orders', action_frames), ('holdings', position_frames)]:
        parquet_new(pd.concat(frames, ignore_index=True), directory / f'{name}.parquet')
    return result


def run_review(settings, reference, *, progress=lambda _: None):
    import xgboost as xgb

    start = time.monotonic()
    baseline = read_json_reference(settings, reference)
    spec = baseline['spec']
    if (baseline['kind'] != 'xgb_open20_baseline_v1' or baseline['num_boost_round'] != ROUNDS
            or spec['model_parameters'] != PARAMETERS or baseline['research_ready'] is not False
            or tuple(pd.Timestamp(spec[key]).date().isoformat() for key in
                     ('train_start', 'validation_start', 'test_start', 'test_end')) != BOUNDARIES
            or xgb.__version__ != baseline['versions']['xgboost'] or not baseline['repeat_model_and_predictions_exact']):
        raise ValueError('模型版本、切分或训练配置与冻结基线不符')
    for name, digest in baseline['implementation_sha256'].items():
        # 收益构建器属于冻结Mart的来源。回放仅使用已验哈希的分区，并逐日对账旧指标。
        if name == 'return_identity.py' and digest == '757b47b655df466a5990fce10b7b3c5cdf8b94fdc6e5037df7c7fd8681d7a433':
            continue
        if sha256(Path(__file__).with_name(name)) != digest:
            raise ValueError(f'冻结模型实现哈希不符 {name}')
    baseline_dir = within_root(settings.warehouse, reference['path']).parent
    for name, digest in [('model.ubj', baseline['model_sha256']), ('daily_metrics.parquet', baseline['daily_metrics_sha256']),
                         ('daily_coverage.parquet', baseline['daily_coverage_sha256'])]:
        if sha256(baseline_dir / name) != digest:
            raise ValueError(f'旧实验产物哈希不符 {name}')
    model = xgb.Booster()
    model.load_model(baseline_dir / 'model.ubj')
    model.set_param({'nthread': PARAMETERS['nthread']})
    source, _, _, calendar = verified_inputs(settings, baseline['acceptance'])
    root = settings.warehouse / 'models' / 'top4_economic_v1'
    root.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='run-', dir=root))
    daily, top, keys = replay_scores(settings, baseline, directory, calendar, model)
    with duckdb.connect() as con:
        original = con.execute('SELECT * FROM read_parquet(?)', [str(baseline_dir / 'daily_metrics.parquet')]).fetchdf()
    pd.testing.assert_frame_equal(daily[original.columns], original, check_dtype=False, atol=1e-12, rtol=1e-12)
    progress({'old_daily_metrics_reproduced': True, 'prediction_days': len(daily)})
    test = daily.loc[daily.stage.eq('test')]
    picks = top.loc[top.stage.eq('test')].copy()
    bars, delisted = execution_bars(settings, source['monthly'], keys, set(picks.security_id), progress)
    portfolios = portfolio_replay(calendar, picks, bars, delisted, directory)
    # 同日全池有可观察标签才归入既有删失分母，同时保留右边界的完整排名与原因。
    picks['any_observed_on_day'] = picks.trade_date.isin(test.loc[test.labels_observed.gt(0), 'trade_date'])
    picks['decision_year'] = picks.label_open_post_entry_date.dt.year
    picks['confirmed_delisted_by_exit'] = [identity in delisted and pd.notna(day) and delisted[identity] <= day
        for identity, day in zip(picks.security_id, picks.label_open_post_exit_date_20)]
    def endpoint(day, identity):
        if pd.isna(day):
            return 'calendar_boundary'
        if identity in delisted and day >= delisted[identity]:
            return 'confirmed_delisted'
        bar = bars.get(day, {}).get(identity)
        if bar is None:
            return 'no_member_bar'
        if pd.isna(bar.identity_warning) or bar.identity_warning:
            return 'identity_conflict'
        if pd.isna(bar.is_suspended):
            return 'unknown_suspension'
        if bar.is_suspended:
            return 'suspended'
        if pd.isna(bar.open_post) or bar.open_post <= 0 or pd.isna(bar.open_post_verified) or not bar.open_post_verified:
            return 'missing_or_unverified_open'
        return 'post_open_present'
    picks['entry_diagnostic'] = [endpoint(day, identity)
        for identity, day in zip(picks.security_id, picks.label_open_post_entry_date)]
    picks['exit_diagnostic'] = [endpoint(day, identity)
        for identity, day in zip(picks.security_id, picks.label_open_post_exit_date_20)]
    missing = (picks.loc[~picks.observed].groupby(['strategy', 'decision_year', 'any_observed_on_day', STATUS,
                                                'confirmed_delisted_by_exit', 'entry_diagnostic', 'exit_diagnostic'])
               .size().rename('rows').reset_index())
    parquet_new(daily, directory / 'daily_prediction.parquet')
    parquet_new(picks, directory / 'test_top4.parquet')
    parquet_new(missing, directory / 'missing_top4.parquet')
    outputs = {path.name: file_reference(settings, path) for path in sorted(directory.glob('*.parquet'))}
    report = dict(policy='top4_economic_v1', source=reference, acceptance=baseline['acceptance'],
        model_sha256=baseline['model_sha256'], model_spec=spec, research_ready=False, partitions=baseline['partitions'],
        exclusions=baseline['exclusions'], reproduced_old_daily_metrics=True, ranking_rows=int(daily.candidates.sum()),
        prediction={name: prediction_summary(group) for name, group in daily.groupby('stage')},
        test_years={str(year): prediction_summary(group) for year, group in test.groupby('decision_year')},
        test_regimes={name: prediction_summary(group) for name, group in test.groupby('environment')},
        paired_xgb_vs_reversal=paired_uncertainty(test, calendar), missing_top4=missing.to_dict('records'),
        backtest=portfolios, execution={name: asdict(cfg) for name, cfg in SCENARIOS.items()},
        initial_cash=INITIAL, hold_market_days=HOLD, cycle_market_days=CYCLE, fixed_buy_cap_prior_close_multiple=1.03,
        portfolio_date_range=[str(calendar[calendar >= BOUNDARIES[2]][0].date()), str(calendar[-1].date())],
        outputs=outputs, output_bytes=sum((directory / name).stat().st_size for name in outputs),
        implementation_sha256={name: sha256(Path(__file__).with_name(name)) for name in
                               ('top4_research.py', 'top4_portfolio.py')},
        versions={'pandas': pd.__version__, 'duckdb': duckdb.__version__, 'numpy': np.__version__, 'xgboost': xgb.__version__},
        elapsed_seconds=time.monotonic()-start)
    # JSON中保留未定义指标为NULL，例如无因子对照的IC。
    payload = json.loads(pd.Series(report).to_json(double_precision=15))
    json_new(directory / 'review.json', payload)
    return directory / 'review.json', report['output_bytes']
