"""Explicit offline import and read-only evidence queries."""
from datetime import date
import json
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.config import load_settings
from quant_core.csmar_financial import check, default_manifest, import_files, read, source_inputs
from quant_core.csmar_query import query_asof
from quant_core.csmar_source import FIELDS
from quant_core.csmar_verify import acceptance


def main():
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path)
    ops = parser.add_subparsers(dest='op',required=True)
    for name in ('inspect','import'):
        op = ops.add_parser(name)
        op.add_argument('--input',type=Path,required=True)
        op.add_argument('--docs',type=Path,required=True)
        op.add_argument('--date-map',type=Path)
        op.add_argument('--export-info',type=Path)
    for name in ('check','query-asof'):
        op = ops.add_parser(name)
        op.add_argument('--manifest',type=Path)
        if name=='check':
            op.add_argument('--source-bytes',action='store_true',help='reconcile every original CSV cell and rejected byte range')
            op.add_argument('--write-acceptance',action='store_true',help='publish a new immutable local verification receipt')
        if name=='query-asof':
            op.add_argument('--security',required=True)
            op.add_argument('--period',required=True,type=date.fromisoformat)
            op.add_argument('--field',choices=FIELDS,required=True)
            op.add_argument('--at',required=True)
    args=parser.parse_args()
    settings=load_settings(args.config)
    if args.op in ('inspect','import'):
        opts=(args.input,args.docs,read(args.date_map) if args.date_map else None,
              read(args.export_info) if args.export_info else None)
        if args.op=='inspect':
            result=source_inputs(*opts)
        else:
            path,reused=import_files(settings,*opts)
            result=dict(manifest=str(path),reused=reused)
    else:
        path=args.manifest or default_manifest(settings)
        if args.op=='query-asof':
            result=query_asof(settings,path,args.security,args.period,args.field,args.at)
        else:
            manifest,quality=check(settings,path)
            result=dict(release=manifest['id'],manifest=str(path),research_status=quality['research_status'],
                        tables=quality['tables'],missing=quality['missing'],quality=manifest['quality'])
            if args.source_bytes or args.write_acceptance:
                audit=acceptance(settings,path,manifest,quality,write=args.write_acceptance)
                result.update(source_bytes_checked=audit['source_bytes_checked'],known_case_status=audit['case_checks']['status'])
                if args.write_acceptance:
                    result['receipt']=audit['receipt']
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
