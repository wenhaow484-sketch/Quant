"""八项财务与估值特征 V7。collect 与 collect-basis 采集定向证据，其余操作均可离线。"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.csmar_financial import read
from quant_core.ml_coverage_queue import RELEASE, plan
from quant_core.replay_inputs import FrozenReader


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['plan','collect','collect-basis','extract','evidence','build','verify','export','summary','next','card'])
    parser.add_argument('--refs',type=Path,default=RELEASE,help='已冻结输入引用')
    parser.add_argument('--output-dir',type=Path)
    parser.add_argument('--code')
    parser.add_argument('--date')
    args=parse_command(parser, read_only=('summary', 'next', 'card'))
    s=load_settings()
    if args.action=='plan':
        result=plan(s)
    else:
        pins=read(args.refs)
        if args.action in ('collect','collect-basis'):
            from quant_core.ml_coverage_filings import collect_targets
            result=collect_targets(s,pins['plan'],basis_for=pins['collection'] if args.action=='collect-basis' else None)
        elif args.action=='extract':
            from quant_core.ml_coverage_filings import extract_cells
            result=extract_cells(s,pins['collection'],pins['basis'])
        elif args.action=='evidence':
            from quant_core.ml_coverage_evidence import build_evidence
            result=build_evidence(s,pins)
        elif args.action=='build':
            from quant_core.ml_coverage_panel import build
            result=build(s,pins)
        elif args.action=='verify':
            from quant_core.legacy_campaigns.ml_coverage_release import verify
            result=verify(s,pins)
        elif args.action=='export':
            from quant_core.legacy_campaigns.ml_coverage_release import export
            if not args.output_dir:
                parser.error('--output-dir is required for export')
            result=export(s,pins,args.output_dir)
        elif args.action=='next':
            from quant_core.legacy_campaigns.ml_coverage_release import revenue_frontier
            result=revenue_frontier(s,pins)
        elif args.action=='card':
            from datetime import date
            import re
            from quant_core.legacy_campaigns.ml_coverage_release import card
            if not args.date or not re.fullmatch(r'\d{6}\.(SH|SZ)',args.code or ''):
                parser.error('card requires --code and --date')
            result=card(s,pins,args.code,date.fromisoformat(args.date))
        else:
            from quant_core.ml_profit_release import aggregate
            result=[row for row in aggregate(FrozenReader(s),pins)[0] if row['pool']=='price_volume']
    print(json.dumps(result,ensure_ascii=False,default=str,allow_nan=False))


if __name__=='__main__':
    main()
