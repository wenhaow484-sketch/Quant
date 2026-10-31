"""显式Core版本的独立后复权重叠核验；与指定月共用预算，默认不联网。"""
import argparse
import json
from pathlib import Path

import _bootstrap
from quant_core.config import load_settings
from quant_core.bulk_month import load_month_plan
from quant_core.cross_bridge import BridgeSession,make_bridge_plan
from quant_core.market_month import immutable_report,file_reference,read_json_reference


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--config')
    sub=parser.add_subparsers(dest='command',required=True)
    plan=sub.add_parser('plan');plan.add_argument('--selection',required=True)
    plan.add_argument('--start',required=True);plan.add_argument('--end',required=True)
    plan.add_argument('--target-period',required=True);plan.add_argument('--write',action='store_true')
    run=sub.add_parser('run');run.add_argument('--plan',required=True);run.add_argument('--write',action='store_true')
    run.add_argument('--max-new-calls',type=int,default=0);run.add_argument('--authorize-new-requests',action='store_true')
    run.add_argument('--allow-http-this-run',action='store_true')
    for child in (plan,run):child.add_argument('--parent-price-plan',required=True)
    args=parser.parse_args();settings=load_settings(args.config)
    parent,_=load_month_plan(settings,args.parent_price_plan)
    if args.command=='plan':
        selection=read_json_reference(settings,file_reference(settings,Path(args.selection)))
        periods={args.start[:4]+'-'+args.start[4:6],args.end[:4]+'-'+args.end[4:6]}
        refs=[r for r in selection['core_references'] if r['period'] in periods]
        value=make_bridge_plan(settings,parent,refs,selection['calendar_reference'],
            start=args.start,end=args.end,target_period=args.target_period)
        result={'dry_run':not args.write,'tasks':len(value['tasks']),'stocks':len(value['symbols']),
            'sessions':value['market_sessions'],'campaign':parent['campaign'],'business_budget':parent['budget']}
        if args.write:result['plan_path']=str(immutable_report(settings,'adjusted_overlap_plan',value))
    else:
        value=read_json_reference(settings,file_reference(settings,Path(args.plan)))
        session=BridgeSession(settings,parent,value,max_new_calls=args.max_new_calls,
            authorize_new_requests=args.authorize_new_requests,allow_http=args.allow_http_this_run,
            on_progress=lambda e:print(json.dumps(e,ensure_ascii=False),flush=True))
        result={'dry_run':True,'new_business_calls':0,'tasks':len(value['tasks'])}
        if args.write:
            report=session.run()
            result={k:report[k] for k in ('status','pass','used_business_calls','new_business_calls','stopped_reason','report_reference')}
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
