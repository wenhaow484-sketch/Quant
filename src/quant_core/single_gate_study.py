"""冻结历史行情上的单因子准入研究。报价排名与成交账户分别评价。"""
import json
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
from .infra.parquet import parquet_new

from .config import PROJECT_ROOT
from .experiment_samples import KEYS
from .lab_market_formulas import catalog, published_jobs
from .market_factor_diagnostics import label_sources
from .market_formula import compile_formula
from .market_formula_store import _calculate, _context
from .infra.publication import PublicationReader

PROTOCOL = PROJECT_ROOT / 'research/factors/single_gate_20261121.json'


def _aligned(left, right):
    if not left.index.is_unique or not right.index.is_unique or not left.index.equals(right.index):
        raise ValueError('冻结月分区的证券、代码或交易日不匹配')


def _read(con, reader, reference, columns):
    frame = con.read_parquet(str(reader.file(reference))).select(*KEYS, *columns).df()
    frame['trade_date'] = pd.to_datetime(frame.trade_date).dt.normalize()
    return frame.set_index(KEYS).sort_index()


def load_month(con, reader, market, jobs, labels, plan, month, cutoff):
    release = market['months'][month]
    pin = labels[month]
    if any(pin[k] != release['source'][k] for k in ('base_core', 'open_selection')):
        raise ValueError('行情和标签的 Core 版本不一致')
    definitions = plan['factors']
    builtins = [item['negative_builtin'] for item in definitions.values() if 'negative_builtin' in item]
    base = _read(con, reader, release['data'], ['entry_candidate', 'feature_available_at',
                                              'earliest_decision_at', *builtins])
    feature = pd.to_datetime(base.feature_available_at, utc=True)
    decision = pd.to_datetime(base.earliest_decision_at, utc=True)
    signal = base.index.get_level_values('trade_date')
    if (not (feature.dt.tz_convert('Asia/Shanghai').dt.tz_localize(None).dt.normalize() == signal).all()
            or (decision.notna() & ~feature.lt(decision)).any()):
        raise ValueError('信号时钟不符')
    columns = ['label_open_post_entry_date']
    for h in plan['horizons']:
        columns.extend([f'label_open_post_{h}', f'label_open_post_valid_{h}',
                        f'label_open_post_available_at_{h}', f'label_open_post_exit_date_{h}'])
    target = _read(con, reader, pin['data'], columns)
    _aligned(base, target)
    entry = pd.to_datetime(target.label_open_post_entry_date)
    for h in plan['horizons']:
        mature = pd.to_datetime(target[f'label_open_post_available_at_{h}'], utc=True)
        exit_day = pd.to_datetime(target[f'label_open_post_exit_date_{h}'])
        y = target[f'label_open_post_{h}']
        valid = target[f'label_open_post_valid_{h}'].eq(True) & np.isfinite(y)
        mature_day = mature.dt.tz_convert('Asia/Shanghai').dt.tz_localize(None).dt.normalize()
        if (valid & ~((entry > signal) & exit_day.gt(entry) & mature_day.ge(exit_day))).any():
            raise ValueError('有效收益与开盘进出或成熟时点不符')
        base[f'y{h}'] = y.where(valid & mature.le(cutoff))
    for name, item in definitions.items():
        if 'negative_builtin' in item:
            base[name] = -base[item['negative_builtin']]
            continue
        if item.get('published'):
            job, lookback = jobs[name]
            part = reader.json(job['months'][month])
            inputs, _ = _context(market, month, lookback)
            if (part['inputs'] != inputs or part['period'] != month or part['definition'] != job['definition']):
                raise ValueError('已发布因子月份或来源不匹配')
            extra = _read(con, reader, part['data'], ['entry_candidate', 'value'])
        else:
            formula = compile_formula(item['expression'])
            inputs, dates = _context(market, month, formula.lookback)
            extra = _calculate(reader, formula, inputs, dates, month)
            extra['trade_date'] = pd.to_datetime(extra.trade_date).dt.normalize()
            extra = extra.set_index(KEYS).sort_index()
        _aligned(base, extra)
        if not extra.entry_candidate.equals(base.entry_candidate):
            raise ValueError('因子与行情的可入池资格不一致')
        base[name] = extra.value
    return base.loc[base.entry_candidate.eq(True), [*definitions, *[f'y{h}' for h in plan['horizons']]]].reset_index()


def _corr(x, y):
    a, b = x - x.mean(), y - y.mean()
    denom = np.linalg.norm(a) * np.linalg.norm(b)
    return float(np.dot(a, b) / denom) if denom > 0 else np.nan


def _rank(values):
    return pd.Series(values, copy=False).rank(method='average').to_numpy()


def measure(x, y, minimum):
    finite = np.isfinite(x)
    matched = finite & np.isfinite(y)
    n = int(matched.sum())
    result = dict(candidates=len(x), valid=int(finite.sum()), pairs=n, ic=np.nan, rank_ic=np.nan,
                  rank_target_ic=np.nan, top_spread=np.nan)
    if n < minimum:
        return result
    a, b = x[matched], y[matched]
    ranks = _rank(b)
    result.update(ic=_corr(a, b), rank_ic=_corr(_rank(a), ranks), rank_target_ic=_corr(a, ranks))
    # 先以信号日可见的值分组，再读取该组已经成熟的报价。
    signal_rank = _rank(x)
    selected = (signal_rank - 0.5) / finite.sum() >= 0.8
    if (matched & selected).any():
        result['top_spread'] = float(y[matched & selected].mean() - b.mean())
    return result


def admission(summary, threshold):
    return summary.loc[summary.ic.gt(threshold) & summary.rank_ic.gt(threshold)].sort_values(
        ['rank_ic', 'factor'], ascending=[False, True])['factor'].tolist()


def comparison(day, selected):
    # 所有方法使用相同的当日可见候选，不使用未来报价选择持仓。
    pool = day.loc[np.isfinite(day[selected]).all(axis=1)].copy()
    ranks = pool[selected].rank(method='average', pct=True)
    pool['equal_rank'] = ranks.mean(axis=1)
    pool['best_single'] = pool[selected[0]]
    return pool


def _aggregate(daily):
    return daily.groupby(['factor', 'horizon'], as_index=False).agg(
        ic=('ic', 'mean'), rank_ic=('rank_ic', 'mean'), rank_target_ic=('rank_target_ic', 'mean'),
        top_spread=('top_spread', 'mean'), days=('ic', 'count'), pairs=('pairs', 'sum'),
        valid=('valid', 'sum'), candidates=('candidates', 'sum'))


def run(settings, output):
    plan = json.loads(PROTOCOL.read_bytes())
    pins = catalog()
    if pins['market']['sha256'] != plan['market_sha256']:
        raise ValueError('行情版本与登记方案不同')
    reader = PublicationReader(settings)
    market, jobs = published_jobs(reader, pins, reader.json(pins['market'])['sources']['frozen'])
    labels = label_sources(reader, sorted(market['months']), market['sources'])
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    selected = []
    report = dict(market=plan['market_sha256'], stages={})
    picks = []
    with duckdb.connect(config={'threads': 2}) as con:
        for stage in ('screen', 'evaluation'):
            start, end = plan[stage]
            cutoff = pd.Timestamp(end + ' 23:59:59', tz='Asia/Shanghai')
            rows = []
            for month in pd.period_range(start, end, freq='M').astype(str):
                frame = load_month(con, reader, market, jobs, labels, plan, month, cutoff)
                for date, day in frame.loc[frame.trade_date.between(start, end)].groupby('trade_date', sort=True):
                    for name in plan['factors']:
                        for h in plan['horizons']:
                            stat = measure(day[name].to_numpy(), day[f'y{h}'].to_numpy(), plan['min_pairs'])
                            rows.append(dict(date=date, factor=name, horizon=h, **stat))
                    if stage == 'evaluation' and len(selected) >= plan['minimum_components']:
                        common = comparison(day, selected)
                        for model in ('equal_rank', 'best_single'):
                            h = plan['primary_horizon']
                            stat = measure(common[model].to_numpy(), common[f'y{h}'].to_numpy(), plan['min_pairs'])
                            rows.append(dict(date=date, factor=model, horizon=h, **stat))
                            if date >= pd.Timestamp('2024-12-31'):
                                top = common.sort_values([model, 'security_id'], ascending=[False, True]).head(4)
                                picks.append(top[KEYS].assign(model=model, rank=np.arange(1, len(top)+1)))
                if month.endswith(('-06', '-12')):
                    print(stage, month, flush=True)
            daily = pd.DataFrame(rows)
            parquet_new(daily, output / (stage + '.parquet'))
            summary = _aggregate(daily)
            report['stages'][stage] = json.loads(summary.to_json(orient='records', double_precision=14))
            if stage == 'screen':
                selected = admission(summary.loc[summary.horizon.eq(plan['primary_horizon'])], plan['threshold'])
                report['admitted'] = selected
                print('Admitted:', selected, flush=True)
    if picks:
        parquet_new(pd.concat(picks, ignore_index=True), output / 'picks.parquet')
    reader.confirm_unchanged()
    (output / 'summary.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    return report
