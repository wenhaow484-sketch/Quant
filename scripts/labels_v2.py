"""历史V2复现与查询入口；新预测标签使用open_returns.py，此处不再扩展训练目标。"""
import json
from pathlib import Path

import _bootstrap
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.config import load_settings
from quant_core.cross_storage import read_core_reference,query_cross_month
from quant_core.labels_v2 import build_labels_v2
from quant_core.labels_v2_storage import publish_labels_v2,query_labels_v2
from quant_core.market_cache import combined_calendar
from quant_core.infra.artifacts import read_json_reference, file_reference
from quant_core.infra.hashing import fingerprint


def main():
    parser=ExplicitArgumentParser(description=__doc__);parser.add_argument('--config')
    sub=parser.add_subparsers(dest='command',required=True)
    build=sub.add_parser('build');build.add_argument('--selection',required=True);build.add_argument('--base-publication',required=True);build.add_argument('--period',required=True)
    build.add_argument('--max-exit-delay',type=int,default=20);build.add_argument('--write',action='store_true')
    query=sub.add_parser('query');query.add_argument('--selection',required=True);query.add_argument('--sql',required=True)
    args=parser.parse_args();settings=load_settings(args.config)
    reference=file_reference(settings,Path(args.selection));selection=read_json_reference(settings,reference)
    if args.command=='query':
        print(query_labels_v2(settings,reference,args.sql).to_json(orient='records',date_format='iso',force_ascii=False,indent=2));return
    import pandas as pd
    import duckdb
    with duckdb.connect(str(settings.state/('cross_month_'+args.period.replace('-','')+'.duckdb')),read_only=True) as con:
        row=con.execute('SELECT quality_path,quality_sha256 FROM mart_publications WHERE publication_id=?',[args.base_publication]).fetchone()
    if not row:raise ValueError('没有明确V1版本')
    quality=read_json_reference(settings,{'path':row[0],'sha256':row[1]})
    if quality['source_versions']!=selection['core_references']:raise ValueError('V1与V2选择的Core版本不一致')
    calendars=selection.get('calendar_references') or [selection['calendar_reference']]
    calendar=combined_calendar(settings,calendars,[r['period'] for r in selection['core_references']])
    if fingerprint(calendar.strftime('%Y%m%d').tolist())!=quality['calendar_version']:raise ValueError('V1/V2市场日历版本不同')
    base=query_cross_month(settings,args.period,'SELECT * FROM cross_mart.dataset',publication_id=args.base_publication)
    groups={name:[] for name in ('daily_prices','status_daily','universe')};delisted={}
    for ref in selection['core_references']:
        tables,q=read_core_reference(settings,ref)
        for name in groups:groups[name].append(tables[name])
        for fact in q.get('known_later_delisted_coverage',[]):delisted[fact['stock_code']]=fact['known_delisting_date']
    tables={name:pd.concat(parts,ignore_index=True) for name,parts in groups.items()}
    sources=selection['core_references']+[{'base_v1_publication':args.base_publication,'selection':reference}]
    frame,report=build_labels_v2(base,tables,calendar,source_versions=sources,delisted=delisted,max_exit_delay=args.max_exit_delay)
    result={'dry_run':not args.write,'report':report}
    if args.write:result['publication']=publish_labels_v2(settings,frame,report)
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
