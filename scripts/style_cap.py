"""读取或重现独立的直接历史市值与 BP V2 发布。"""
import argparse
from datetime import date
import json
from pathlib import Path
import re

import duckdb
import pandas as pd

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.csmar_financial import read
from quant_core.style_cap_panel import PINS, PROTOCOL, build, raw_records
from quant_core.style_cap_sources import fetch, market_tasks
from quant_core.style_review import StyleReview
from quant_core.infra.hashing import sha256


def releases(view):
    pins=read(PINS)
    current={k:view.r.json(pins[k]) for k in ('sources','panel','quality','diagnostics')}
    protocol=sha256(PROTOCOL)
    if (any(v['dependencies']['protocol']!=protocol for v in current.values()) or
        current['panel']['dependencies']['parent']!=view.pins['panel'] or
        current['panel']['dependencies']['sources']!=pins['sources'] or
        any(current[k]['dependencies']['panel']!=pins['panel'] for k in ('quality','diagnostics'))):
        raise ValueError('release dependencies do not match')
    return pins,current


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    cmd=parser.add_subparsers(dest='command',required=True)
    for verb in ('sources','panel','quality','diagnose','verify','plan','examples'):
        cmd.add_parser(verb)
    results=cmd.add_parser('results')
    results.add_argument('--table',choices=('stages','flags','quarterly','summary','correlations','spreads','quantiles','reasons','events','gap_windows'),default='summary')
    lookup=cmd.add_parser('card')
    lookup.add_argument('stock')
    lookup.add_argument('day')
    table=cmd.add_parser('monthly')
    table.add_argument('--month')
    table.add_argument('--pool',choices=('all','price_volume'))
    table.add_argument('--output',type=Path,help='原样导出完整聚合 CSV')
    collect=cmd.add_parser('fetch')
    collect.add_argument('phase',choices=('probe','monthly'))
    public=cmd.add_parser('import-public')
    public.add_argument('directory',type=Path)
    args=parse_command(parser, read_only=('results', 'card', 'monthly', 'examples', 'plan', 'verify'), action='command')
    settings=load_settings()
    if args.command=='import-public':
        from quant_core.style_cap_sources import import_public
        result=import_public(settings,args.directory)
    elif args.command=='sources':
        from quant_core.style_cap_financial import inspect_sources
        result=inspect_sources(settings)
    elif args.command=='panel':
        result=build(settings)
    elif args.command=='quality':
        from quant_core.style_cap_results import review
        result=review(settings)
    elif args.command=='diagnose':
        from quant_core.style_cap_diagnostics import diagnose
        result=diagnose(settings)
    elif args.command=='fetch':
        result=str(fetch(settings,args.phase))
    else:
        view=StyleReview(settings)
        r=view.r
        if args.command=='plan':
            result={k:len(market_tasks(view,k)) for k in ('probe','monthly')}
            print(json.dumps(result));return
        pins,rel=releases(view)
        q=rel['quality']['outputs']
        if args.command=='verify':
            for ref in (pins['probe'],*pins['collections']):
                r.file(ref)
            for ref in r.json(pins['public_filings'])['outputs'].values(): r.file(ref)
            for entries in raw_records(view,pins).values():
                for item in entries:
                    record=item['record']
                    meta=r.json(dict(path=record['manifest_path'],sha256=record['manifest_sha256']))
                    r.file(dict(path=meta['parquet_path'],sha256=meta['parquet_sha256']))
            for manifest in (rel['quality'],rel['diagnostics'],rel['sources'],r.json(rel['panel']['shared'])):
                for ref in manifest['outputs'].values(): r.file(ref)
            diag=r.json(rel['diagnostics']['outputs']['parts'])['months']
            for m in rel['panel']['months']:
                for part in (rel['panel']['months'][m],diag[m]):
                    for ref in r.json(part)['outputs'].values(): r.file(ref)
            result=rel['panel']['statistics']
        elif args.command=='monthly':
            path=r.file(q['monthly'])
            if args.output:
                if args.pool or args.month:
                    parser.error('--output exports the complete frozen table')
                if args.output.exists() and sha256(args.output)!=q['monthly']['sha256']:
                    raise FileExistsError('不同版本请另选文件名')
                if not args.output.exists():
                    with args.output.open('xb') as out: out.write(path.read_bytes())
                result=str(args.output)
            else:
                frame=pd.read_csv(path)
                if args.pool: frame=frame.loc[frame.pool.eq(args.pool)]
                if args.month: frame=frame.loc[frame.month.eq(args.month)]
                print(frame.to_string(index=False));return
        elif args.command=='examples':
            print(r.file(q['examples']).read_text(encoding='utf8'));return
        elif args.command=='results':
            with duckdb.connect() as con:
                dic=q if args.table in q else rel['diagnostics']['outputs']
                table=con.read_parquet(str(r.file(dic[args.table])))
                if args.table=='gap_windows': table=table.limit(50)
                print(table.df().to_string(index=False))
            return
        else:
            if not re.fullmatch(r'[0-9]{6}\.(SZ|SH)',args.stock): parser.error('代码须含交易所')
            day=date.fromisoformat(args.day)
            m=day.strftime('%Y-%m')
            if m not in rel['panel']['months']: parser.error('日期超出冻结样本')
            raw=r.file(r.json(rel['panel']['months'][m])['outputs']['characteristics'])
            with duckdb.connect() as con:
                f=con.execute('''SELECT stock_code,trade_date,feature_available_at,plain_close,direct_cap,market_a,
                    market_common,report_period,first_disclosure,report_age_days,parent_equity,other_equity,book_value,
                    direct_reason,book_reason,book_source,anchor_source,anchor_public,anchor_from,
                    size,bp,cap_batch,retrieved_at FROM read_parquet(?) WHERE stock_code=? AND trade_date=?''',
                    [str(raw),args.stock,day]).df()
            print(f.T.to_string(header=False) if len(f) else '当天没有冻结候选');return
    print(json.dumps(result,ensure_ascii=False,default=str,indent=2))


if __name__=='__main__':
    main()
