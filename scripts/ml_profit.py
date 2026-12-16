"""V5 当期盈利字段核验、复算和查询。只有 collect 会访问公告网站。"""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))

import duckdb
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.csmar_financial import read
from quant_core.ml_profit_evidence import RELEASE,build_evidence
from quant_core.ml_profit_filings import collect,extract
from quant_core.ml_profit_panel import build_panel
from quant_core.ml_profit_priority import rank,selected
from quant_core.ml_profit_release import aggregate,export,verify
from quant_core.replay_inputs import FrozenReader


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['rank','collect','extract','build-evidence','build-panel','build-remaining','verify',
                                          'summary','monthly','remaining','export','card'])
    parser.add_argument('--pool',choices=['all','price_volume'],default='price_volume')
    parser.add_argument('--month')
    parser.add_argument('--code')
    parser.add_argument('--date')
    parser.add_argument('--output-dir',type=Path)
    args=parse_command(parser, read_only=('summary', 'monthly', 'card'))
    s=load_settings()
    r=FrozenReader(s)
    if args.action=='rank':
        print(json.dumps(rank(s)));return
    p=read(RELEASE)
    if args.action=='remaining':
        print(json.dumps(r.json(p['remaining'])['statistics'],ensure_ascii=False,indent=2));return
    actions={'collect':lambda:collect(s,selected(s,p['priority'])),'extract':lambda:extract(s,p['documents']),
             'build-evidence':lambda:build_evidence(s,p['filings']),'build-panel':lambda:build_panel(s,p['evidence']),
             'build-remaining':lambda:rank(s,current_panel=p['panel']),'verify':lambda:verify(s,p)}
    if args.action in actions:
        print(json.dumps(actions[args.action](),ensure_ascii=False,indent=2));return
    if args.action=='export':
        if not args.output_dir:
            parser.error('export requires --output-dir')
        export(r,p,args.output_dir);return
    if args.action=='card':
        from datetime import date
        import re
        if not args.code or not re.fullmatch(r'\d{6}\.(SH|SZ)',args.code) or not args.date:
            parser.error('card requires --code and --date')
        day=date.fromisoformat(args.date)
        panel=r.json(p['panel'])
        ref=panel['months'].get(day.strftime('%Y-%m'))
        if not ref:
            parser.error('date outside frozen panel')
        month=r.json(ref)
        with duckdb.connect() as con:
            for n in ('model_features','delta'):
                con.read_parquet(str(r.file(month['outputs'][n]))).create_view(n)
            data=con.execute("""SELECT f.security_id,f.trade_date,f.parent_earnings_yield_ttm,f.parent_roe_ttm,
                f.consolidated_roa_ttm,d.report_period,d.parent_proof,d.net_proof,d.book_proof,d.asset_proof,
                d.parent_cny,d.net_cny,d.eq_end,d.eq_prior,d.asset_end,d.asset_prior FROM model_features f
                LEFT JOIN delta d USING(security_id,stock_code,trade_date) WHERE f.stock_code=? AND f.trade_date=?""",
                [args.code,day]).df()
        print(data.to_string(index=False));return
    summary,monthly=aggregate(r,p)
    values=summary if args.action=='summary' else monthly
    print(json.dumps([v for v in values if v['pool']==args.pool and
                      (not args.month or v.get('month')==args.month)],ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
