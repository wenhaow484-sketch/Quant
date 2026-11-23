"""在实验登记时绑定行情发布和公式结果；训练只读已验收月分区。"""
import json

from .config import PROJECT_ROOT
from .experiment_samples import KEYS

TRAINING_FORMULAS = ('amount_stability_20', 'overnight_trend_120', 'volume_stability_20', 'low_max_20')


def catalog():
    result = json.loads((PROJECT_ROOT / 'config' / 'market_formula_inputs_v1.json').read_bytes())
    if set(result['factors']) != set(TRAINING_FORMULAS):
        raise ValueError('训练公式清单与登记的输入名称不符')
    return result


def published_jobs(reader, pins, acceptance):
    market = reader.json(pins['market'])
    if market['kind'] != 'market_factor_history_v1' or market['sources']['frozen'] != acceptance:
        raise ValueError('公式与训练行情的冻结来源不一致')
    jobs = {}
    for name, item in pins['factors'].items():
        job = reader.json(item['job'])
        definition = reader.json(job['definition'])
        if (job['state'] != 'complete' or job['market_ref'] != pins['market']
                or set(job['months']) != set(market['months'])
                or job['definition']['sha256'] != item['definition_sha256']
                or definition['expression'] != item['expression'] or definition['name'] != item['name']):
            raise ValueError('公式发布、月份或定义不匹配')
        jobs[name] = (job, definition['lookback'])
    return market, jobs


def monthly_values(reader, con, market, job, lookback, month, mart, name):
    from .market_formula_store import _context
    source = market['months'][month]['source']
    selections = [row['selection'] for row in mart['versions'] if row['period'] == month]
    if selections != [source['open_selection']] or reader.json(selections[0])['base_core'] != source['base_core']:
        raise ValueError('公式月与标签月的开盘行情不一致')
    partition = reader.json(job['months'][month])
    inputs, _ = _context(market, month, lookback)
    if (partition['period'] != month or partition['definition'] != job['definition']
            or partition['inputs'] != inputs):
        raise ValueError('公式分区的输入或定义不一致')
    frame = con.read_parquet(str(reader.file(partition['data']))).select(*KEYS, 'entry_candidate', 'value').df()
    return frame.rename(columns={'value': name, 'entry_candidate': 'formula_candidate'})
