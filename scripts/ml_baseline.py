"""本地历史Mart和固定参数XGBoost探索实验。"""
import argparse
import json
from pathlib import Path
import socket
import time
from unittest.mock import patch

import _bootstrap  # noqa: F401
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.history_runner import history_catalog
from quant_core.infra.hashing import sha256
from quant_core.infra.artifacts import file_reference, read_json_reference
from quant_core.ml_mart import build_history_marts
from quant_core.infra.resources import peak_working_set


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['build', 'train'])
    parser.add_argument('--acceptance', type=Path, required=True)
    parser.add_argument('--acceptance-sha', required=True)
    parser.add_argument('--config')
    parser.add_argument('--month', action='append')
    args = parse_command(parser)
    settings = load_settings(args.config)
    ref = file_reference(settings, args.acceptance)
    if ref['sha256'] != args.acceptance_sha:
        parser.error('历史验收报告哈希与指定版本不符')
    acceptance = read_json_reference(settings, ref)
    plan = read_json_reference(settings, acceptance['history_plan'])
    ledgers = [settings.state / 'api_control.duckdb', history_catalog(settings, plan)]
    before = [sha256(p) for p in ledgers]
    start = time.monotonic()
    with patch.object(socket.socket, 'connect', side_effect=AssertionError('研究实验禁止联网')):
        if args.action == 'build':
            root, summaries = build_history_marts(settings, ref, only=args.month,
                progress=lambda value: print(json.dumps(value, ensure_ascii=False), flush=True))
            result = {'mart': str(root), 'months': len(summaries), 'rows': sum(s['rows'] for s in summaries.values()),
                      'parquet_bytes': sum((root / f'{p}.parquet').stat().st_size for p in summaries)}
        else:
            if args.month:
                parser.error('训练须读取全部70个月的已发布月分区')
            from quant_core.ml_experiment import run_baseline
            result = run_baseline(settings, ref)
    if [sha256(p) for p in ledgers] != before:
        raise RuntimeError('运行期间原请求/历史台账发生变化')
    print(json.dumps(result | {'runtime_seconds': time.monotonic() - start,
        'peak_working_set_bytes': peak_working_set(), 'ledger_hashes_equal': True}, ensure_ascii=False))


if __name__ == '__main__':
    main()
