"""零请求重放冻结XGBoost及Top4候选组合。"""
import argparse
import json
from pathlib import Path
import socket
import time
from unittest.mock import patch

import _bootstrap  # noqa: F401
from quant_core.infra.cli import parse_command
from quant_core.infra.resources import peak_working_set
from quant_core.config import load_settings
from quant_core.history_runner import history_catalog
from quant_core.infra.hashing import sha256
from quant_core.infra.artifacts import file_reference, read_json_reference
from quant_core.top4_research import run_review


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--experiment', type=Path, required=True)
    parser.add_argument('--experiment-sha', required=True)
    parser.add_argument('--config')
    args = parse_command(parser)
    settings = load_settings(args.config)
    ref = file_reference(settings, args.experiment)
    if ref['sha256'] != args.experiment_sha:
        parser.error('旧实验清单与明确指定的版本不符')
    baseline = read_json_reference(settings, ref)
    acceptance = read_json_reference(settings, baseline['acceptance'])
    plan = read_json_reference(settings, acceptance['history_plan'])
    ledgers = [settings.state / 'api_control.duckdb', history_catalog(settings, plan)]
    before = [sha256(path) for path in ledgers]
    start = time.monotonic()
    with patch.object(socket.socket, 'connect', side_effect=AssertionError('研究实验禁止联网')):
        report, parquet_bytes = run_review(settings, ref,
            progress=lambda update: print(json.dumps(update, ensure_ascii=False), flush=True))
    if [sha256(path) for path in ledgers] != before or sha256(args.experiment) != ref['sha256']:
        raise RuntimeError('原请求/历史台账或实验清单发生变化')
    print(json.dumps({'report': str(report), 'output_bytes': parquet_bytes + report.stat().st_size,
        'runtime_seconds': time.monotonic() - start, 'peak_working_set_bytes': peak_working_set(),
        'source_hashes_unchanged': True}, ensure_ascii=False))


if __name__ == '__main__':
    main()
