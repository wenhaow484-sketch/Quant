"""Multi-horizon factor diagnostics without changing candidates using future labels."""

from itertools import combinations

import numpy as np
import pandas as pd

from .cross_section import METHOD_VERSION, transform_features
from .factor_diagnostics import evaluate_factor_day
from .lab_data import save_frame
from .lab_spec import resolved
from .lab_training import bounds, months


def group_weights(frame, factor, groups):
    selected = frame.loc[frame[factor].notna()]
    if len(selected) < 20 or selected[factor].nunique() < 2:
        return {number: {} for number in range(1, groups + 1)}
    bucket = np.ceil(selected[factor].rank(method='average', ascending=False) / len(selected) * groups)
    return {number: {security: 1 / len(part) for security in part.security_id}
            for number in range(1, groups + 1) for part in [selected.loc[bucket.eq(number)]]}


def target_turnover(previous, current):
    """Half L1 target-weight change, including cash; excludes mark-to-market drift."""
    if previous is None:
        return np.nan
    securities = set(previous) | set(current)
    cash_change = abs(sum(previous.values()) - sum(current.values()))
    return .5 * (sum(abs(current.get(key, 0.) - previous.get(key, 0.)) for key in securities) + cash_change)


def evaluate_day(frame, factors, groups, previous):
    daily, strata, correlations = [], [], []
    for factor in factors:
        stats, tiers = evaluate_factor_day(frame, factor, groups, label_column='target')
        pairs = frame.loc[frame.observed & frame[factor].notna(), [factor, 'target']]
        stats['ic'] = (pairs[factor].corr(pairs.target) if len(pairs) >= 20 and pairs.nunique().gt(1).all() else np.nan)
        # 全候选等权报价参照仍报告可观察数；缺失标签不用于改变选股或分组。
        stats['pool_observed'] = int(frame.observed.sum())
        stats['pool_quote_return'] = frame.loc[frame.observed, 'target'].mean()
        weights = group_weights(frame, factor, groups)
        for row in tiers:
            number = row['quantile']
            row['target_turnover'] = target_turnover(previous.get((factor, number)), weights[number])
            row['complete_labels'] = row['selected'] > 0 and row['selected'] == row['observed']
            row['excess_quote_return'] = row['quote_return'] - stats['pool_quote_return']
            previous[factor, number] = weights[number]
        stats['top_minus_bottom_quote'] = tiers[0]['quote_return'] - tiers[-1]['quote_return']
        daily.append(stats)
        strata.extend(tiers)
    for left, right in combinations(factors, 2):
        pair = frame[[left, right]].dropna()
        valid = len(pair) >= 20 and pair.nunique().gt(1).all()
        correlations.append(dict(trade_date=frame.trade_date.iloc[0], left=left, right=right, pairs=len(pair),
                                 spearman=pair.rank().corr().iloc[0, 1] if valid else np.nan))
    return daily, strata, correlations


def quote_paths(strata, calendar):
    """Separate H non-overlapping signal phases. An unknown leg poisons its path.

    这里只是无成本后复权开盘报价路径，不是撮合账本，也不是可实施多空。
    每个路径仅用完整组内标签，缺口不能补零或跳过后继续复利。
    """
    result = []
    for keys, part in strata.groupby(['stage', 'horizon', 'factor_id', 'quantile'], sort=True):
        stage, horizon, factor, quantile = keys
        part = part.sort_values('trade_date').copy()
        locations = calendar.get_indexer(part.trade_date)
        if (locations < 0).any():
            raise ValueError('分组信号不在市场日历内')
        part['phase'] = locations % horizon
        for offset, name in ((1,'entry_date'), (int(horizon)+1,'realization_date')):
            part[name] = [calendar[i] if i < len(calendar) else pd.NaT for i in locations + offset]
        for phase, rows in part.groupby('phase'):
            known_returns = rows.quote_return.where(rows.complete_labels & rows.realization_date.notna())
            path = (1 + known_returns).cumprod(skipna=False)
            result.extend(dict(stage=stage, horizon=horizon, factor_id=factor, quantile=quantile,
                               phase=int(phase), trade_date=row.trade_date, signal_date=row.trade_date,
                               entry_date=row.entry_date, realization_date=row.realization_date, quote_nav=value)
                          for row, value in zip(rows.itertuples(), path))
    return pd.DataFrame(result)


def diagnose(data, spec, folder, progress):
    spec = resolved(spec)
    limits = bounds(spec)
    daily, strata, correlations = [], [], []
    previous = {}
    for horizon in spec['diagnostic_horizons']:
        parameters = spec | {'horizon': horizon}
        for month in months(data, parameters | {'train': parameters['validation']}):
            progress(f'单因子诊断 · {horizon} 日 · {month}')
            frame = data.monthly(month, parameters)
            frame = frame.loc[frame.decision.ge(limits[1]) & frame.decision.lt(limits[3])].copy()
            if frame.empty:
                continue
            frame, _ = transform_features(frame, spec['factors'], spec['feature_transform'], spec['mad_scale'])
            frame['stage'] = np.where(frame.decision.lt(limits[2]), 'validation', 'diagnostic')
            cutoff = frame.stage.map({'validation': limits[2], 'diagnostic': limits[3]})
            frame['observed'] = frame.target.notna() & frame.maturity.lt(cutoff)
            for (stage, _), group in frame.groupby(['stage', 'trade_date'], sort=True):
                rows, tiers, pairs = evaluate_day(group, spec['factors'], spec['diagnostic_groups'],
                                                  previous.setdefault((horizon, stage), {}))
                daily.extend(row | dict(stage=stage, horizon=horizon) for row in rows)
                strata.extend(row | dict(stage=stage, horizon=horizon) for row in tiers)
                correlations.extend(row | dict(stage=stage, horizon=horizon) for row in pairs)
    if not daily:
        raise ValueError('诊断区间没有可预测候选')
    days = pd.DataFrame(daily)
    groups = pd.DataFrame(strata)
    yearly = days.assign(year=days.trade_date.dt.year).groupby(
        ['stage', 'horizon', 'factor_id', 'year'], as_index=False).agg(
            days=('rank_ic', 'size'), valid_days=('rank_ic', 'count'), rank_ic=('rank_ic', 'mean'),
            ic=('ic', 'mean'), candidates=('candidates', 'sum'), pairs=('pairs', 'sum'),
            factor_missing=('factor_missing', 'sum'), top_minus_bottom_quote=('top_minus_bottom_quote', 'mean'))
    tables = dict(daily=days, groups=groups, yearly=yearly,
                  correlations=pd.DataFrame(correlations, columns=['trade_date','left','right','pairs','spearman','stage','horizon']),
                  quote_paths=quote_paths(groups, data.calendar))
    outputs = {name: save_frame(data.settings, folder, 'factor_' + name, table) for name, table in tables.items()}
    return dict(outputs=outputs, factors=spec['factors'], horizons=spec['diagnostic_horizons'],
                groups=spec['diagnostic_groups'], feature_transform=spec['feature_transform'],
                method=METHOD_VERSION, min_samples=20, research_ready=False)
