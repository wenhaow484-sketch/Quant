"""只读复算两项登记公式的覆盖、Top4 账户对照和同池检验。"""
import argparse
import json

import duckdb
import pandas as pd

import _bootstrap
from quant_core.config import load_settings
from quant_core.lab_store import LabStore
from quant_core.lab_market_formulas import published_jobs
from quant_core.published_experiments import PublicationReader
from quant_core.selection_experiment import paired_net_returns


def compare(settings, runs):
    store, reader = LabStore(settings), PublicationReader(settings)
    navs, predictions, metrics, coverage, fingerprints = {}, {}, {}, {}, {}
    spec_base = None
    fixed = dict(mode='train', algorithm='XGBoost', schedule='static', horizon=20, depth=3, rounds=120,
                 learning_rate=0.05, feature_transform='raw', target_transform='raw', missing_flags=False,
                 train='2021-01-04', validation='2024-01-01', evaluation='2025-01-01', end='2026-10-30',
                 start='2025-01-02', stop='2026-10-30', candidate_policy='frozen_momentum',
                 initial_cash=1_000_000, positions=4, hold=20, interval=21, phase=-1,
                 incomplete_cycle_policy='do_not_start', stamp_policy='custom', segments=[],
                 fees=dict(commission=.0003, minimum=5., stamp=.0005, slippage=.001))
    with duckdb.connect(config={'threads':2}) as con:
        def read(ref):
            return con.read_parquet(str(reader.file(ref))).df()

        for name, run in runs.items():
            record = store.result(run)
            item, = record['results']
            model, account, spec = item['prediction'], item['account'], item['spec']
            if any(spec[k] != v for k,v in fixed.items()):
                raise ValueError('账户或训练参数与原登记方案不符')
            base = ['mom_5','mom_10','mom_20','realized_vol_20','amount_ratio_5_20']
            if spec['factors'] != base + ([] if name == 'base' else [name]):
                raise ValueError('模型因子与固定三组方案不符')
            comparable = {k:v for k,v in spec.items() if k not in ('model_name','name','factors')}
            signature = [(v['cutoff'],v['rows'],v['valid_from']) for v in model['versions']]
            if spec_base is None:
                spec_base = comparable, signature, account['contract']
            if (comparable, signature, account['contract']) != spec_base:
                raise ValueError('模型参数、训练分母或模拟契约不一致')
            fingerprints[name] = store.get(run)['published']['sha256']
            if name != 'base':
                pins = record['sources']['market_formulas']
                market = reader.json(pins['market'])
                _, jobs = published_jobs(reader,pins,market['sources']['frozen'])
                job, _ = jobs[name]
                rows = [reader.json(ref) for ref in job['months'].values()]
                for row in rows:
                    reader.file(row['data'])
                coverage[name] = dict(months=len(rows), valid=sum(r['statistics']['valid'] for r in rows),
                    candidates=sum(r['statistics']['candidates'] for r in rows),
                    stage=[s for s in model['coverage'] if s['factor']==name])
            predictions[name] = model['parts']
            for v in model['versions']:
                reader.file(v['model'])
            output = account['outputs']
            for ref in output.values():
                reader.file(ref)
            nav = read(output['nav'])
            nav.attrs['initial_cash'] = spec['initial_cash']
            navs[name] = nav
            phases = read(output['phase_metrics']).set_index('phase').sort_index()
            if phases.index.tolist() != list(range(21)) or nav.duplicated(['date','phase']).any():
                raise ValueError('账户起点不完整或有重复估值')
            end = nav.loc[nav.date.eq(nav.date.max())].set_index('phase').sort_index().equity/spec['initial_cash']-1
            pd.testing.assert_series_equal(end, phases.total_return, check_names=False)
            if name == 'base':
                base_returns = end
            orders, ranking = read(output['orders']), read(output['ranking'])
            pd.testing.assert_index_equal(end.index, base_returns.index)
            metrics[name] = dict(days=nav.date.nunique(),median_return=end.median(), min_return=end.min(),
                max_return=end.max(), positive=int(end.gt(0).sum()), better_than_base=int(end.gt(base_returns).sum()),
                median_paired_gain=(end-base_returns).median(), median_max_drawdown=phases.max_drawdown.median(),
                median_cost=phases.costs.median(), fees=phases.fees.median(), slippage=phases.slippage.median(),
                unfilled=int(orders.status.ne('simulated').sum()), attempts=len(orders), rank_ic=ranking.rank_ic.mean(),
                valid_days=int(ranking.rank_ic.count()), top_quote=ranking.top_quote.mean(),
                training=signature, checks=account['checks'])

        counts = {}
        for name, parts in predictions.items():
            if set(parts) != set(predictions['base']):
                raise ValueError('预测月份不一致')
            n = 0
            for month, refs in parts.items():
                keys = 'select security_id,stock_code,trade_date,stage from read_parquet(?)'
                base_paths = [str(reader.file(r)) for r in predictions['base'][month]]
                paths = [str(reader.file(r)) for r in refs]
                count, distinct = con.execute('select count(*),count(distinct (security_id,trade_date)) from ('+keys+')',[paths]).fetchone()
                changed = con.execute('select count(*) from (('+keys+' except all '+keys+') union all ('+
                                      keys+' except all '+keys+'))',[base_paths, paths, paths, base_paths]).fetchone()[0]
                if changed or distinct != count:
                    raise ValueError('完整预测池有新增、遗失或重复证券日')
                n += count
            counts[name] = n
    plan = dict(primary_pairs=[(k,'base') for k in runs if k!='base'], repeats=4000,
                seed=20261103, block_lengths=[21,42])
    return dict(publications=fingerprints, coverage=coverage, prediction_rows=counts,
                accounts=metrics, paired=paired_net_returns(navs,plan))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('base','amount_stability_20','overnight_trend_120'):
        parser.add_argument(key)
    print(json.dumps(compare(load_settings(), vars(parser.parse_args())), ensure_ascii=False, indent=2, allow_nan=False))
