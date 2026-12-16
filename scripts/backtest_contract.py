"""离线核验/重放冻结Top4，或只读查看已发布契约对照。"""
import argparse
import json
from pathlib import Path
import socket
from unittest.mock import patch

import _bootstrap  # noqa: F401
from quant_core.infra.cli import parse_command
from quant_core.infra.resources import peak_working_set
from quant_core.config import load_settings
from quant_core.contract_replay import run_comparison
from quant_core.frozen_inputs import read_published_comparison
from quant_core.infra.artifacts import file_reference


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('compare','verify-legacy','inspect'))
    parser.add_argument('--config')
    parser.add_argument('--review', type=Path)
    parser.add_argument('--review-sha')
    parser.add_argument('--facts', type=Path)
    parser.add_argument('--facts-sha')
    parser.add_argument('--contract',type=Path,default=_bootstrap.PROJECT_ROOT/'config/backtest_contract_abc.json')
    parser.add_argument('--manifest',type=Path)
    parser.add_argument('--manifest-sha')
    args = parse_command(parser, read_only=('inspect', 'verify-legacy'))
    settings = load_settings(args.config)

    def reference(path, digest):
        if path is None or digest is None:
            parser.error('必须同时明确指定来源路径和SHA-256')
        ref = file_reference(settings,path)
        if ref['sha256'] != digest:
            parser.error('来源文件与明确指定SHA-256不符')
        return ref

    with patch.object(socket.socket,'connect',side_effect=AssertionError('回放禁止联网')), \
         patch.object(socket.socket,'connect_ex',side_effect=AssertionError('回放禁止联网')):
        if args.action == 'inspect':
            report = read_published_comparison(settings,reference(args.manifest,args.manifest_sha))
            print(json.dumps({k:report[k] for k in ('run_id','operation','actual_date_range','sessions','baseline_financial_match','validation','configuration')},ensure_ascii=False,indent=2))
        else:
            path = run_comparison(settings,reference(args.review,args.review_sha),reference(args.facts,args.facts_sha),args.contract,
                progress=lambda x: print(json.dumps(x,ensure_ascii=False),flush=True),peak_memory=peak_working_set,
                verify_only=args.action == 'verify-legacy')
            print(json.dumps(dict(manifest=str(path),sha256=file_reference(settings,path)['sha256']),ensure_ascii=False),flush=True)


if __name__ == '__main__':
    main()
