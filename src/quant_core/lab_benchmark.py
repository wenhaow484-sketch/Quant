"""Date-aligned excess statistics against a pinned price-index publication."""

import duckdb
import numpy as np
import pandas as pd

from .lab_data import save_frame


def relative_statistics(dates, strategy_nav, benchmark_nav):
    dates = pd.DatetimeIndex(dates)
    strategy = np.asarray(strategy_nav, dtype=float)
    benchmark = np.asarray(benchmark_nav, dtype=float)
    if (not len(dates) or not dates.is_unique or not dates.is_monotonic_increasing
            or len(dates) != len(strategy) or len(dates) != len(benchmark)
            or not np.isfinite(strategy).all() or not np.isfinite(benchmark).all()
            or (strategy <= 0).any() or (benchmark <= 0).any()):
        raise ValueError('净值和指数必须逐日对齐、有限且为正')
    account_returns = strategy / np.r_[1., strategy[:-1]] - 1
    index_returns = benchmark / np.r_[1., benchmark[:-1]] - 1
    curve = pd.DataFrame(dict(date=dates, strategy_nav=strategy, benchmark_nav=benchmark,
                              relative_nav=strategy / benchmark, excess_return=account_returns - index_returns))
    rows = []
    for period, use in [('all', np.ones(len(dates), dtype=bool)),
                        *[(str(year), dates.year == year) for year in sorted(set(dates.year))]]:
        excess = curve.excess_return.to_numpy()[use]
        deviation = excess.std(ddof=1) if len(excess) > 1 else np.nan
        strategy_return = np.prod(1 + account_returns[use]) - 1
        benchmark_return = np.prod(1 + index_returns[use]) - 1
        rows.append(dict(period=period, days=int(use.sum()), strategy_return=strategy_return,
                         benchmark_return=benchmark_return, return_difference=strategy_return-benchmark_return,
                         relative_return=(1+strategy_return)/(1+benchmark_return)-1,
                         tracking_error=deviation*np.sqrt(252),
                         information_ratio=excess.mean()/deviation*np.sqrt(252) if deviation > 1e-15 else np.nan))
    return curve, pd.DataFrame(rows)


def evaluate_benchmark(data, parameters, nav, folder):
    code = parameters.get('benchmark', 'none')
    if code == 'none':
        return None
    reference = data.pins['benchmark']
    publication = data.reader.json(reference)
    dates = pd.DatetimeIndex(sorted(nav.date.unique()))
    parts = []
    with duckdb.connect() as connection:
        for month in sorted(set(dates.strftime('%Y-%m'))):
            path = data.reader.file(publication['outputs']['indices_' + month])
            parts.append(connection.execute('SELECT trade_date,open,close,return_type FROM read_parquet(?) WHERE index_code=?',
                                             [str(path), code]).df())
    index = pd.concat(parts).sort_values('trade_date')
    index = index.loc[index.trade_date.between(dates[0], dates[-1])]
    if (index.trade_date.tolist() != dates.tolist() or
            not index.return_type.eq('price_index_no_dividend_reinvestment').all() or
            not np.isfinite(index.open.iloc[0]) or index.open.iloc[0] <= 0):
        raise ValueError('发布的基准与账户日期未完全对齐')
    benchmark = index.close.to_numpy() / index.open.iloc[0]
    paths, summaries = [], []
    for phase, frame in nav.groupby('phase'):
        frame = frame.sort_values('date')
        if frame.date.tolist() != dates.tolist():
            raise ValueError('回测相位日期不完整')
        curve, summary = relative_statistics(dates, frame.equity / parameters['initial_cash'], benchmark)
        paths.append(curve.assign(phase=phase))
        summaries.append(summary.assign(phase=phase))
    return dict(code=code, source=reference, return_type='price_index_no_dividend_reinvestment',
                nav=save_frame(data.settings, folder, 'benchmark_nav', pd.concat(paths, ignore_index=True)),
                metrics=save_frame(data.settings, folder, 'benchmark_metrics', pd.concat(summaries, ignore_index=True)))
