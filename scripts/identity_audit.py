"""审计已选70个月的证券身份与收益窗口，零供应商请求。"""
import argparse
import json
from pathlib import Path
import socket
from unittest.mock import patch

import _bootstrap  # noqa: F401
from quant_core.infra.cli import parse_command
from quant_core.infra.resources import peak_working_set
from quant_core.config import load_settings
from quant_core.history_runner import history_catalog
from quant_core.identity_audit import scan_history
from quant_core.infra.hashing import sha256
from quant_core.infra.artifacts import file_reference, read_json_reference


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--acceptance', type=Path, required=True)
    parser.add_argument('--acceptance-sha', required=True)
    parser.add_argument('--lifecycle-evidence', type=Path, help='改为生成已核验摘牌的独立标签状态修订')
    parser.add_argument('--lifecycle-evidence-sha')
    parser.add_argument('--exchange-evidence', type=Path, help='只将官方退市名录与既有审计首末日期对照')
    parser.add_argument('--exchange-evidence-sha')
    parser.add_argument('--existing-audit', type=Path)
    parser.add_argument('--existing-audit-sha')
    parser.add_argument('--config')
    args = parse_command(parser)
    settings = load_settings(args.config)
    ref = file_reference(settings, args.acceptance)
    if ref['sha256'] != args.acceptance_sha:
        parser.error('明确的历史验收版本不符')
    acceptance = read_json_reference(settings, ref)
    plan = read_json_reference(settings, acceptance['history_plan'])
    ledgers = [settings.state / 'api_control.duckdb', history_catalog(settings, plan)]
    before = [sha256(path) for path in ledgers]
    with patch.object(socket.socket, 'connect', side_effect=AssertionError('身份审计禁止联网')):
        if args.exchange_evidence:
            from quant_core.identity_exchange_screen import screen_exchange_lists
            if args.lifecycle_evidence or not args.existing_audit:
                parser.error('名录反查需要既有审计，不与摘牌状态修订同运行')
            evidence = file_reference(settings, args.exchange_evidence)
            audit = file_reference(settings, args.existing_audit)
            if evidence['sha256'] != args.exchange_evidence_sha or audit['sha256'] != args.existing_audit_sha:
                parser.error('明确的官方名录或既有审计版本不符')
            result = screen_exchange_lists(settings, ref, audit, evidence)
        elif args.lifecycle_evidence:
            from quant_core.identity_lifecycle_audit import lifecycle_revision
            evidence = file_reference(settings, args.lifecycle_evidence)
            if evidence['sha256'] != args.lifecycle_evidence_sha:
                parser.error('明确的官方事实清单版本不符')
            result = lifecycle_revision(settings, ref, evidence)
        else:
            result = scan_history(settings, ref, progress=lambda info: print(json.dumps(info), flush=True))
    if [sha256(path) for path in ledgers] != before:
        raise RuntimeError('审计期间原请求或历史台账发生变化')
    print(json.dumps(dict(audit=str(result), peak_working_set_bytes=peak_working_set(), ledger_hashes_equal=True)))


if __name__ == '__main__':
    main()
