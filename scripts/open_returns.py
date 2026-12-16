"""后复权open增量Core及统一收益标签；仅缓存/离线构建，绝不采集。"""
import json
from pathlib import Path

import _bootstrap
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.config import load_settings
from quant_core.market_cache import combined_calendar
from quant_core.infra.artifacts import file_reference, read_json_reference, immutable_report
from quant_core.open_returns import return_config
from quant_core.post_open_core import build_open_core,publish_open_core,open_bridge,query_open_core
from quant_core.open_returns_storage import build_open_mart,publish_open_mart,query_open_mart,history_companion_plan


def main():
    parser=ExplicitArgumentParser(description=__doc__);parser.add_argument('--config')
    commands=parser.add_subparsers(dest='command',required=True)
    for name in ('extend','bridge','build','plan'):
        sub=commands.add_parser(name);sub.add_argument('--selection',required=True);sub.add_argument('--write',action='store_true')
        if name in ('build','plan'):
            sub.add_argument('--horizons',type=int,nargs='+');sub.add_argument('--default-horizon',type=int)
    query=commands.add_parser('query');query.add_argument('--selection',required=True);query.add_argument('--layer',choices=('core','mart'),required=True);query.add_argument('--sql',required=True)
    args=parser.parse_args();settings=load_settings(args.config)
    reference=file_reference(settings,Path(args.selection));selection=read_json_reference(settings,reference)
    if args.command=='query':
        function=query_open_core if args.layer=='core' else query_open_mart
        print(function(settings,reference,args.sql).to_json(orient='records',date_format='iso',force_ascii=False,indent=2));return
    result={'dry_run':not args.write,'new_business_calls':0,'research_ready':False}
    if args.command=='extend':
        frame,report=build_open_core(settings,selection['base_core'],selection['raw_references'])
        if args.write:result['selection']=publish_open_core(settings,frame,report)
    elif args.command=='bridge':
        periods=[read_json_reference(settings,r)['period'] for r in selection['core_references']]
        calendar=combined_calendar(settings,selection['calendar_references'],periods)
        report=open_bridge(settings,selection['core_references'],selection['probe_reference'],calendar)
        if args.write:result['bridge_reference']=file_reference(settings,immutable_report(settings,'post_open_bridge',report))
    else:
        config=return_config(settings);horizons=args.horizons or config['horizons'];default=args.default_horizon or config['default_horizon']
        if args.command=='plan':
            history=read_json_reference(settings,selection['history_plan'])
            report=history_companion_plan(settings,history,current_selections=selection['current_selections'],
                calendars=selection['calendars'],horizons=horizons,open_core_references=selection.get('open_core_references',[]))
            if args.write:result['plan_reference']=file_reference(settings,immutable_report(settings,'post_open_history_companion',report))
        else:
            periods=[read_json_reference(settings,r)['period'] for r in selection['core_references']]
            calendar=combined_calendar(settings,selection['calendar_references'],periods)
            frame,report=build_open_mart(settings,core_references=selection['core_references'],feature_selection=selection['feature_selection'],
                calendar=calendar,bridge_references=selection.get('bridge_references',[]),horizons=horizons,default_horizon=default,
                identity_resolution_references=selection.get('identity_resolution_references'))
            if args.write:result['selection']=publish_open_mart(settings,frame,report)
    result['report']=report
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
