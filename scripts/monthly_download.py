"""通用月发现→冻结分母→价格→独立候选Core；默认不写入、不联网。"""
import argparse
import json
from pathlib import Path

import _bootstrap
from quant_core.config import load_settings
from quant_core.bulk_month import load_month_plan
from quant_core.bulk_month_dataset import build_month_candidate
from quant_core.bulk_month_storage import publish_month_candidate,query_month_candidate
from quant_core.cross_storage import core_reference
from quant_core.market_cache import choose_month_caches
from quant_core.market_month import (make_market_plan,save_market_plan,load_market_plan,run_market_month,
    read_json_reference,immutable_report,file_reference)
from quant_core.market_period import month_period
from quant_core.monthly_forecast import june_measurements,forecast_month


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--config')
    sub=parser.add_subparsers(dest='command',required=True)
    plan=sub.add_parser('plan');plan.add_argument('--year',type=int,required=True);plan.add_argument('--month',type=int,required=True)
    plan.add_argument('--business-budget',type=int,default=100);plan.add_argument('--campaign-version',type=int,default=1)
    plan.add_argument('--legacy-run');plan.add_argument('--source-catalog',action='append',default=[])
    plan.add_argument('--reference-plan',required=True);plan.add_argument('--reference-publication',required=True)
    plan.add_argument('--write',action='store_true')
    plan.add_argument('--post-open',action='store_true',help='新计划同时获取后复权open和close')
    run=sub.add_parser('run');run.add_argument('--plan',required=True);run.add_argument('--write',action='store_true')
    run.add_argument('--max-new-calls',type=int,default=0);run.add_argument('--authorize-new-requests',action='store_true')
    run.add_argument('--allow-http-this-run',action='store_true')
    run.add_argument('--lifecycle-evidence',help='绑定本月价格计划的官方生命周期增补JSON；不改冻结分母')
    build=sub.add_parser('build');build.add_argument('--price-plan',required=True);build.add_argument('--write',action='store_true')
    query=sub.add_parser('query');query.add_argument('--price-plan',required=True);query.add_argument('--publication-id',required=True);query.add_argument('--sql',required=True)
    args=parser.parse_args();settings=load_settings(args.config)
    if args.command=='plan':
        reference_plan,_=load_month_plan(settings,args.reference_plan)
        reference=core_reference(settings,reference_plan,args.reference_publication)
        quality=read_json_reference(settings,reference['quality']);measure=june_measurements(settings,reference)
        period=month_period(args.year,args.month)
        caches=choose_month_caches(settings,period,legacy_run=args.legacy_run,catalogs=args.source_catalog,post_open=args.post_open)
        value=make_market_plan(settings,args.year,args.month,caches=caches,budget=args.business_budget,version=args.campaign_version,
            unit_contract=quality['unit_contract'],evidence_refs=[quality['pool_review']] if quality.get('pool_review') else [],measurement=measure,post_open=args.post_open)
        forecast=forecast_month(value,measure)
        result={'dry_run':not args.write,'campaign':value['campaign'],'fingerprint':value['fingerprint'],
            'calendar':value['calendar'],'batch_size':value['batch_size'],'stock_pool_status':'DISCOVERY_PENDING',
            'forecast':forecast,'tasks':value['discovery_tasks'],'cache_references':caches,
            'execution_authorized':False,'research_ready':False}
        if args.write:
            result['plan_path']=str(save_market_plan(settings,value))
            result['forecast_report']=str(immutable_report(settings,'market_month_forecast',forecast))
    elif args.command=='run':
        value=load_market_plan(settings,args.plan)
        result=run_market_month(settings,args.plan,max_new_calls=args.max_new_calls,authorize_new_requests=args.authorize_new_requests,
            allow_http=args.allow_http_this_run,lifecycle_evidence=(file_reference(settings,Path(args.lifecycle_evidence)) if args.lifecycle_evidence else None),
            on_progress=lambda e:print(json.dumps(e,ensure_ascii=False),flush=True)) if args.write else {
                'dry_run':True,'campaign':value['campaign'],'new_business_calls':0,'execution_authorized':False}
    elif args.command=='build':
        value,pool=load_month_plan(settings,args.price_plan);tables,report=build_month_candidate(settings,value,pool)
        result={k:report[k] for k in ('period','campaign','structural_pass','expected_security_days','missing_key_counts','research_ready')}
        result['dry_run']=not args.write
        if args.write:
            result['coverage_report']=str(immutable_report(settings,'market_month_coverage',report))
            if report['structural_pass']:result['publication']=publish_month_candidate(settings,tables,report)
            else:result['publication_blocked']=True
    else:
        value,_=load_month_plan(settings,args.price_plan)
        print(query_month_candidate(settings,args.sql,args.publication_id,plan=value).to_json(orient='records',date_format='iso',force_ascii=False,indent=2));return
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
