"""归母利润 V6 的只读取数、复算和发布核验。collect 是唯一取新公告的命令。"""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))

from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.csmar_financial import read
from quant_core.ml_finance_data import load_parent_profit_month
from quant_core.ml_parent_filings import extract
from quant_core.ml_parent_panel import build_panel
from quant_core.legacy_campaigns.ml_parent_results import export,verify
from quant_core.ml_parent_review import RELEASE,collect
from quant_core.ml_parent_versions import build_versions
from quant_core.ml_profit_release import aggregate
from quant_core.replay_inputs import FrozenReader


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['summary','monthly','card','verify','collect','review','build-versions','build-panel','export'])
    parser.add_argument('--pool',choices=['all','price_volume'],default='price_volume')
    parser.add_argument('--month')
    parser.add_argument('--code')
    parser.add_argument('--date')
    parser.add_argument('--output-dir',type=Path)
    args=parse_command(parser, read_only=('summary', 'monthly', 'card'))
    settings=load_settings()
    r=FrozenReader(settings)
    if args.action=='collect':
        print(json.dumps(collect(settings)));return
    refs=read(RELEASE)
    actions={'verify':lambda:verify(settings,refs),'build-versions':lambda:build_versions(settings,refs['reviews']),
             'build-panel':lambda:build_panel(settings,refs['versions']),
             'review':lambda:extract(settings,refs['documents'],r.file(r.json(refs['reviews'])['plan']))}
    if args.action in actions:
        print(json.dumps(actions[args.action](),indent=2,ensure_ascii=False));return
    if args.action=='export':
        if not args.output_dir:
            parser.error('export requires --output-dir')
        print(json.dumps(export(settings,refs,args.output_dir),indent=2,ensure_ascii=False));return
    if args.action=='card':
        from datetime import date
        import re
        if not args.date or not re.fullmatch(r'\d{6}\.(SH|SZ)',args.code or ''):
            parser.error('card requires --date and --code')
        day=date.fromisoformat(args.date)
        frame=load_parent_profit_month(day.strftime('%Y-%m'),settings=settings)
        print(frame.loc[(frame['stock_code']==args.code)&(frame['trade_date']==day.isoformat())].to_string(index=False));return
    summary,months=aggregate(r,refs)
    rows=summary if args.action=='summary' else months
    print(json.dumps([x for x in rows if x['pool']==args.pool and (not args.month or x.get('month')==args.month)],
                     ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
