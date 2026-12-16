"""独立审计 get_fina_reports 的历史截止条件。"""

import argparse
from pathlib import Path

import _bootstrap
from quant_core.infra.cli import parse_command

from quant_core import financial_cutoff_audit as audit
from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.infra.hashing import sha256
from quant_core.replay_inputs import FrozenReader


def published_result(settings, run, ipo_run):
    release = audit.read(PROJECT_ROOT / 'config/financial_cutoff_audit_release_v1.json')
    if run != release['run']:
        return None
    if ipo_run not in (None, run) or sha256(audit.CONFIG) != release['config_sha256']:
        raise ValueError('已发布的审计批次须使用冻结选例及该批招股原件')
    reader = FrozenReader(settings)
    for key in (
        'raw_receipt',
        'ipo_cells',
        'ipo_directory',
        'ipo_documents',
        'intervening_policy_notices',
        'delivery_checks',
    ):
        reader.file(release[key])
    result = reader.file(release['result'])
    if audit.read(result)['implementation_sha256'] != sha256(Path(audit.__file__)):
        raise ValueError('请使用发布提交中的审计实现复现此批次')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('collect', 'replay'))
    parser.add_argument('--run', required=True, help='八位日期，可带一个短后缀')
    parser.add_argument('--ipo-run', help='离线复用已手读的招股附录，默认使用本批次')
    args = parse_command(parser)
    settings = load_settings()
    if args.action == 'collect':
        if args.ipo_run:
            parser.error('--ipo-run 只用于 replay')
        result = audit.collect_raw(settings, args.run)
    else:
        expected = published_result(settings, args.run, args.ipo_run)
        result = audit.replay(settings, args.run, args.ipo_run)
        if expected is not None and result != expected:
            raise ValueError('重算与已发布的审计结果有差异')
    print(result)


if __name__ == '__main__':
    main()
