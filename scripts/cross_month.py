"""显式Core版本与日历构建研究候选Mart，默认内存验收；不采集或训练。"""
import json
from pathlib import Path

import _bootstrap
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.config import load_settings
from quant_core.cross_storage import build_selected_mart,publish_cross_month,query_cross_month
from quant_core.market_cache import calendar_days


def main():
    parser=ExplicitArgumentParser(description=__doc__);parser.add_argument('--config')
    sub=parser.add_subparsers(dest='command',required=True)
    build=sub.add_parser('build');build.add_argument('--selection',required=True);build.add_argument('--write',action='store_true')
    query=sub.add_parser('query');query.add_argument('--period',required=True);query.add_argument('--publication-id',required=True);query.add_argument('--sql',required=True)
    args=parser.parse_args();settings=load_settings(args.config)
    if args.command=='query':
        print(query_cross_month(settings,args.period,args.sql,publication_id=args.publication_id).to_json(orient='records',date_format='iso',force_ascii=False,indent=2));return
    path=Path(args.selection).resolve()
    if not path.is_relative_to(settings.reports):raise ValueError('版本选择文件必须在reports内')
    selection=json.loads(path.read_text(encoding='utf-8'))
    calendar=calendar_days(settings,selection['calendar_reference'],selection['target_period'])
    frame,report=build_selected_mart(settings,selection['core_references'],calendar,target_period=selection['target_period'],
        bridge_reference=selection.get('adjustment_bridge_reference'),
        identity_resolution_references=selection.get('identity_resolution_references'))
    result={'dry_run':not args.write,'report':report}
    if args.write:result['publication']=publish_cross_month(settings,frame,report)
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
