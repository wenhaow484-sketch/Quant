"""Verify the registered single-factor results and publish a new immutable local report."""
import argparse
import json
from pathlib import Path
import shutil
from uuid import uuid4

import pandas as pd

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.infra.parquet import read_pinned_parquet
from quant_core.config import load_settings
from quant_core.csmar_indicator_study import block_mean
from quant_core.experiment_inputs import json_values
from quant_core.lab_account import account_run
from quant_core.lab_data import LabInputs
from quant_core.lab_market_formulas import catalog
from quant_core.lab_spec import BASE_FEE, defaults
from quant_core.lab_store import source_pins
from quant_core.infra.artifacts import json_new
from quant_core.infra.hashing import sha256
from quant_core.infra.artifacts import file_reference
from quant_core.formula_service import validated_publish_formula as publish_formula
from quant_core.infra.publication import PublicationReader
from quant_core.selection_experiment import paired_net_returns
from quant_core.single_gate_study import PROTOCOL, _aggregate, admission


def register_formulas(folder):
    plan = json.loads(PROTOCOL.read_bytes())
    market = catalog()['market']
    if market['sha256'] != plan['market_sha256']:
        raise ValueError('研究行情版本与因子库不符')
    daily = read_pinned_parquet(folder / 'screen.parquet')
    if not daily.date.between(*plan['screen']).all() or set(daily.factor) != set(plan['factors']):
        raise ValueError('筛选日期或候选因子不符')
    summary = _aggregate(daily.loc[daily.horizon.eq(plan['primary_horizon'])])
    keys = []
    for name in admission(summary, plan['threshold']):
        item = plan['factors'][name]
        if 'expression' in item:
            keys.append(publish_formula(load_settings(), market, item['name'], item['expression']))
    return keys


def publish(folder):
    settings = load_settings()
    reader = PublicationReader(settings)
    plan = json.loads(PROTOCOL.read_bytes())
    replay_path = PROTOCOL.with_name('single_gate_accounts_20261121.json')
    replay = json.loads(replay_path.read_bytes())
    result = json.loads((folder / 'summary.json').read_bytes())
    if result['market'] != plan['market_sha256']:
        raise ValueError('行情版本与研究方案不符')
    daily = {}
    result['uncertainty'] = {}
    for stage in ('screen', 'evaluation'):
        daily[stage] = read_pinned_parquet(folder / (stage + '.parquet'))
        table = daily[stage]
        start, end = plan[stage]
        if table.duplicated(['date', 'factor', 'horizon']).any() or not table.date.between(start, end).all():
            raise ValueError('评价日或键冲突')
        summary = _aggregate(table)
        pd.testing.assert_frame_equal(summary, pd.DataFrame(result['stages'][stage]), check_dtype=False)
        result['uncertainty'][stage] = {
            name: {metric: block_mean(group.sort_values('date')[metric], 42, replay['repeats'], replay['seed'])
                   for metric in ('ic', 'rank_ic')}
            for name, group in table.loc[table.horizon.eq(plan['primary_horizon'])].groupby('factor')}
        if stage == 'screen':
            if set(table.factor) != set(plan['factors']):
                raise ValueError('单因子候选与预登记不匹配')
            selected = admission(summary.loc[summary.horizon.eq(plan['primary_horizon'])], plan['threshold'])
            if selected != result['admitted']:
                raise ValueError('入选名单与双门槛不一致')
    output = settings.reports / 'single_factor_gate' / uuid4().hex
    output.mkdir(parents=True, exist_ok=False)
    result['outputs'] = {}
    files = [folder / (s + '.parquet') for s in daily] + [PROTOCOL, replay_path]
    if len(selected) >= plan['minimum_components']:
        files.append(folder / 'picks.parquet')
    for path in files:
        destination = output / path.name
        shutil.copyfile(path, destination)
        if sha256(destination) != sha256(path):
            raise ValueError('研究输出复制不一致')
        result['outputs'][path.name] = file_reference(settings, destination)
    result['accounts'] = {}
    if len(selected) >= plan['minimum_components']:
        baseline = defaults(fees=BASE_FEE)
        spec = baseline | {k: v for k, v in replay.items() if k in baseline}
        data = LabInputs(settings, source_pins())
        picks = read_pinned_parquet(reader.file(result['outputs']['picks.parquet']))
        days = data.dates(spec['start'], spec['stop'])
        i = data.calendar.get_loc(days[0])
        signals = data.calendar[i-1:i-1+len(days)]
        values = {}
        for name in ('best_single', 'equal_rank'):
            directory = output / name
            directory.mkdir()
            stats = daily['evaluation'].loc[lambda t: t.factor.eq(name) & t.date.isin(signals)].copy()
            ranking = stats[['date', 'candidates', 'pairs', 'ic', 'rank_ic']].rename(columns={'date': 'signal_date'})
            coverage = stats[['date', 'candidates', 'valid', 'pairs']].rename(columns={'date': 'trade_date'})
            chosen = picks.loc[picks.model.eq(name) & picks.trade_date.isin(signals)]
            model = dict(name=name, horizon=plan['primary_horizon'])
            account = account_run(data, spec, model, directory, print, ranked=(chosen, ranking, coverage))
            values[name] = read_pinned_parquet(reader.file(account['outputs']['nav']))
            values[name].attrs['initial_cash'] = spec['initial_cash']
            metrics = read_pinned_parquet(reader.file(account['outputs']['phase_metrics']))
            result['accounts'][name] = dict(archive=account, median_return=metrics.total_return.median(),
                median_drawdown=metrics.max_drawdown.median(), positive=int(metrics.total_return.gt(0).sum()),
                median_cost=metrics.costs.median())
        ends = {k: v.groupby('phase').equity.last() for k, v in values.items()}
        result['winning_phases'] = int(ends['equal_rank'].gt(ends['best_single']).sum())
        result['paired'] = paired_net_returns(values, replay | dict(primary_pairs=[('equal_rank', 'best_single')]))
    result['code'] = {name: sha256(_bootstrap.PROJECT_ROOT / name) for name in (
        'src/quant_core/single_gate_study.py', 'scripts/publish_single_gate_study.py',
        'src/quant_core/lab_account.py', 'src/quant_core/top4_portfolio.py', 'src/quant_core/market_formula.py')}
    final = output / 'report.json'
    json_new(final, json_values(result))
    return file_reference(settings, final)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('--register-formulas', action='store_true', help='register only admitted new formulas')
    args = parse_command(parser)
    action = register_formulas if args.register_formulas else publish
    print(json.dumps(action(args.directory), ensure_ascii=False), flush=True)
