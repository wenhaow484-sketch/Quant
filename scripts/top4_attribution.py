"""只读复核冻结组合，生成逐笔归因、排名尾部与候选因子诊断。"""
import argparse
import json
from pathlib import Path
import socket
import tempfile
import time
from unittest.mock import patch

import _bootstrap  # noqa: F401
from quant_core.infra.cli import parse_command
import duckdb
import pandas as pd

from quant_core.infra.resources import peak_working_set
from quant_core.config import load_settings, within_root
from quant_core.frozen_source import TOP4_COMMIT, verify_frozen_source, verify_git_source
from quant_core.history_runner import history_catalog
from quant_core.identity_events import official_evidence
from quant_core.infra.artifacts import json_new
from quant_core.infra.parquet import parquet_new
from quant_core.infra.hashing import sha256
from quant_core.infra.artifacts import file_reference, read_json_reference
from quant_core.ml_mart import read_partition, verified_inputs
from quant_core.top4_attribution import reconcile, path_summaries
from quant_core.top4_diagnostics import diagnostics, factor_sources, prepare_factors


def run(settings, review_ref, facts_ref):
    start = time.monotonic()
    review = read_json_reference(settings, review_ref)
    baseline = read_json_reference(settings, review['source'])
    provenance = verify_frozen_source(baseline)
    review_provenance = verify_git_source(review['implementation_sha256'], TOP4_COMMIT,
                                          {'top4_research.py', 'top4_portfolio.py'})
    acceptance = review['acceptance']
    if acceptance != baseline['acceptance'] or review['model_sha256'] != baseline['model_sha256']:
        raise ValueError('冻结回测与原模型来源不一致')
    history, _, _, calendar = verified_inputs(settings, acceptance)
    plan = read_json_reference(settings, history['history_plan'])
    protected = {settings.state/'api_control.duckdb', history_catalog(settings, plan)}
    protected |= {within_root(settings.warehouse, ref['path']) for ref in (review_ref, review['source'], acceptance, facts_ref)}
    baseline_dir = within_root(settings.warehouse, review['source']['path']).parent
    for name, field in [('model.ubj','model_sha256'),('daily_metrics.parquet','daily_metrics_sha256'),
                        ('daily_coverage.parquet','daily_coverage_sha256')]:
        path = baseline_dir/name
        if sha256(path) != baseline[field]:
            raise ValueError(f'冻结基线产物哈希不符 {name}')
        protected.add(path)
    outputs = {}
    for name, ref in review['outputs'].items():
        path = within_root(settings.warehouse, ref['path'])
        if sha256(path) != ref['sha256']:
            raise ValueError(f'冻结回测产物哈希不符 {name}')
        outputs[name] = path
    before = {p:sha256(p) for p in protected}
    facts = read_json_reference(settings, facts_ref)
    if facts['kind'] != 'verified-lifecycle-audit-v1':
        raise ValueError('需要逐份公告事实')
    delist = {}
    for fact in facts['facts']:
        if fact['kind'] == 'delisted':
            official_evidence(settings, fact['official'])
            delist[fact['stock_code']] = pd.Timestamp(fact['date'])
    directory = Path(tempfile.mkdtemp(prefix='top4_attribution_v1-', dir=settings.reports))
    # 旧专题保持原输入范围；通用因子读取不再内置该实验日期。
    factor_periods = [p for p in history['monthly'] if p >= '2024-11']
    sources = factor_sources(settings, history, periods=factor_periods)
    sources['mart'] = []
    for ref in baseline['partitions']:
        if Path(ref['path']).stem >= '2024-11':
            month, path = read_partition(settings, ref)
            if month['acceptance'] != acceptance:
                raise ValueError('因子历史身份来源不符')
            sources['mart'].append(str(path))
    factor_inputs = {Path(p): sha256(Path(p)) for items in sources.values() for p in items}
    with duckdb.connect(config={'threads':4,'memory_limit':'768MB','temp_directory':str(directory/'scratch')}) as con:
        frames = [con.execute('''SELECT * FROM read_parquet(?) WHERE scenario='base'
            AND strategy IN ('xgb','reversal') ORDER BY strategy,phase,date''', [str(outputs[f'{name}.parquet'])]).df()
            for name in ('nav','orders','holdings')]
        lots, daily, blocked, errors = reconcile(*frames, delist)
        if len(daily) != 2*21*441:
            raise ValueError('基本情景策略相位或市场日不全')
        print('Ledger reconciled', flush=True)
        prepare_factors(con, sources, calendar)
        tier = diagnostics(con, [str(p) for name,p in sorted(outputs.items()) if name.startswith('rank_')], delist)
        inputs_rows = con.execute('SELECT count(*) FROM factor_inputs').fetchall()[0][0]
    frames_out = tier | {'trade_attribution':lots, 'daily_reconciliation':daily, 'blocked_sales':blocked}
    refs = {}
    for name, frame in frames_out.items():
        path = directory/(name+'.parquet')
        parquet_new(frame, path)
        refs[name] = file_reference(settings, path)
    if (any(sha256(p) != digest for p,digest in before.items())
            or any(sha256(p) != digest for p,digest in factor_inputs.items())
            or any(sha256(path) != review['outputs'][name]['sha256'] for name,path in outputs.items())):
        raise ValueError('运行期间原研究或台账哈希发生变化')
    source_bytes = sum(Path(p).stat().st_size for items in sources.values() for p in items)
    result = {'kind':'top4_attribution_v1', 'review':review_ref, 'facts':facts_ref, 'frozen_sources':provenance,
        'frozen_review_sources':review_provenance, 'maximum_reconciliation_error':errors,
        'path_summary':path_summaries(lots), 'outputs':refs,
        'candidate_core_rows':inputs_rows, 'factor_source_bytes':source_bytes,
        'factor_source_files':len(factor_inputs),
        'frozen_review_input_bytes':sum(p.stat().st_size for p in outputs.values()),
        'output_parquet_bytes':sum((directory/(name+'.parquet')).stat().st_size for name in refs),
        'elapsed_seconds':time.monotonic()-start, 'peak_working_set_bytes':peak_working_set(),
        'original_hashes_preserved':True, 'research_ready':False}
    path = directory/'attribution.json'
    json_new(path, json.loads(pd.Series(result).to_json(double_precision=15)))
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--review', type=Path, required=True)
    parser.add_argument('--review-sha', required=True)
    parser.add_argument('--facts', type=Path, required=True)
    parser.add_argument('--facts-sha', required=True)
    parser.add_argument('--config')
    args = parse_command(parser)
    settings = load_settings(args.config)
    review = file_reference(settings,args.review)
    facts = file_reference(settings,args.facts)
    if review['sha256'] != args.review_sha or facts['sha256'] != args.facts_sha:
        parser.error('明确的冻结版本哈希不符')
    with patch.object(socket.socket,'connect',side_effect=AssertionError('归因禁止联网')):
        result = run(settings,review,facts)
    print(json.dumps({'report':str(result)}))


if __name__ == '__main__':
    main()
