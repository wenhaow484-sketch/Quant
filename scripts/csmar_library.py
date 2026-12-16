"""Import and inspect versioned CSMAR tables and their financial indicator catalogue."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.csmar_financial import read
from quant_core.csmar_indicator_acceptance import accept
from quant_core.csmar_indicator_library import IndicatorLibrary
from quant_core.csmar_library_store import import_wide, verify_wide
from quant_core.csmar_library_release import RELEASE, publish
from quant_core.csmar_sector_statements import SectorCatalogReader
from quant_core.infra.artifacts import file_reference


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    commands=parser.add_subparsers(dest='command',required=True)
    ingest=commands.add_parser('import')
    ingest.add_argument('--input',action='append',required=True,type=Path)
    ingest.add_argument('--docs',required=True,type=Path)
    ingest.add_argument('--base',type=Path)
    ingest.add_argument('--export-info',type=Path)
    release=commands.add_parser('publish')
    release.add_argument('--wide',required=True,type=Path)
    release.add_argument('--manual-index',required=True,type=Path)
    term=commands.add_parser('term',help='查询已冻结财务科目的历史金额、公告版本及来源行')
    term.add_argument('--security',required=True)
    term.add_argument('--term',required=True)
    term.add_argument('--period',required=True)
    term.add_argument('--at',required=True,help='带时区的时刻，或以北京时间15:01查询的自然日')
    for action in ('check','search','table','history','features','coverage','accept'):
        cmd=commands.add_parser(action)
        cmd.add_argument('--catalog',type=Path)
        if action=='search':
            cmd.add_argument('text')
            cmd.add_argument('--limit',type=int,default=30)
        if action in ('table','history'):
            cmd.add_argument('--start',required=True)
            cmd.add_argument('--end',required=True)
            cmd.add_argument('--limit',type=int,default=100)
        if action=='table':
            cmd.add_argument('--table',required=True)
            cmd.add_argument('--symbol',required=True)
        if action=='history':
            cmd.add_argument('--security',required=True)
            cmd.add_argument('--id',required=True)
        if action=='features':
            keys=cmd.add_mutually_exclusive_group(required=True)
            keys.add_argument('--keys',type=Path,help='JSON array of security_id and timezone-aware decision_at')
            keys.add_argument('--security',action='append')
            cmd.add_argument('--at')
            cmd.add_argument('--id',action='append',required=True)
            cmd.add_argument('--purpose',required=True,choices=['supplier_supported_historical_exploration'])
        if action=='coverage':
            cmd.add_argument('--id')
    args=parse_command(parser, read_only=('term', 'check', 'search', 'table', 'history', 'features', 'coverage'), action='command')
    settings=load_settings()
    if args.command=='import':
        path,reused=import_wide(settings,args.input,args.docs,args.base,
                                declared=read(args.export_info) if args.export_info else None)
    elif args.command=='term':
        from quant_core.csmar_indicator_pit import Unavailable
        from quant_core.style_review import query_term
        try:
            fact=query_term(settings,args.security,args.term,args.period,args.at)
        except Unavailable as exc:
            fact=dict(value=None,reason=str(exc))
        print(json.dumps(fact,default=str,ensure_ascii=False,allow_nan=False))
        return
    elif args.command=='publish':
        path,reused=publish(settings,args.wide,args.manual_index)
    else:
        ref=file_reference(settings,args.catalog) if args.catalog else read(RELEASE)['catalog']
        if args.command=='accept':
            path,reused=accept(settings,ref)
        else:
            if args.command=='features' and ref!=read(RELEASE)['catalog']:
                parser.error('features requires a release with a pinned research acceptance')
            reader_class = SectorCatalogReader if args.catalog and args.command!='features' else IndicatorLibrary
            with reader_class(settings,ref if args.catalog and args.command!='features' else None) as lib:
                if args.command=='search':
                    if not 1<=args.limit<=500:
                        parser.error('limit must be between 1 and 500')
                    result=lib.find(args.text,args.limit)
                elif args.command=='history':
                    result=lib.history(args.security,args.id,args.start,args.end,args.limit)
                elif args.command=='table':
                    result=dict(version=lib.release['id'],purpose='source_lookup',source_table=args.table,
                                rows=lib.native_rows(args.table,args.symbol,args.start,args.end,args.limit))
                elif args.command=='features':
                    if args.security and not args.at:
                        parser.error('--at is required with --security')
                    candidates=read(args.keys) if args.keys else [dict(security_id=s,decision_at=args.at) for s in args.security]
                    result=lib.features(candidates,args.id,purpose=args.purpose)
                else:
                    pinned=read(RELEASE)
                    if pinned['catalog']!=ref:
                        parser.error('this catalogue has no pinned acceptance reference; run accept explicitly')
                    receipt=lib.reader.json(pinned['acceptance'])
                    if receipt['dependencies']['catalog']!=ref or receipt['dependencies']['engine']!=lib.rules:
                        raise ValueError('research implementation or data version differs from the accepted pair')
                    quality=lib.reader.json(receipt['outputs']['quality'])
                    if args.command=='check':
                        verify_wide(settings,lib.wide)
                        lib.reader.file(receipt['outputs']['bounded_signal'])
                        result=dict(status=lib.wide['status'],wide=lib.wide['id'],catalog=lib.release['id'],
                                    tables=len(lib.quality),fields=len(lib.catalog),frozen_keys=quality['rows_in_frozen_pool'],
                                    feature_cells=quality['feature_cells'],models='not_run')
                    else:
                        result=quality['coverage'][args.id] if args.id else quality['coverage']
                print(json.dumps(result,ensure_ascii=False,default=str,allow_nan=False))
                return
    print(json.dumps(dict(manifest=str(path),reused=reused),ensure_ascii=False))


if __name__=='__main__':
    main()
