"""第一阶段有界试点；plan仅生成计划，run需要--write，不能执行全市场行情。"""
import argparse
import hashlib
import json
from pathlib import Path
import _bootstrap

from quant_core.config import load_settings
from quant_core.research_cache import read_cached_inputs,calendar_from_cache
from quant_core.bulk_tasks import pilot_plan
from quant_core.bulk_runner import run_pilot_tasks
from quant_core.bulk_dataset import build_bulk_pilot, june_market_plan
from quant_core.bulk_storage import publish_bulk_pilot, query_bulk_pilot
from quant_core.lake import json_new, sha256


def cached_calendar(settings,legacy_run):
    inputs=read_cached_inputs(settings,legacy_run)
    return calendar_from_cache([(f,m) for f,m in inputs if m['method']=='get_trade_cal'],
                               required_range=('2023-05-01','2023-07-31'))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config');parser.add_argument('--legacy-run')
    sub=parser.add_subparsers(dest='command',required=True)
    sub.add_parser('plan')
    run=sub.add_parser('run');run.add_argument('--write',action='store_true');run.add_argument('--allow-http-this-run',action='store_true')
    run.add_argument('--max-new-calls',type=int,default=30)
    build=sub.add_parser('build');build.add_argument('--write',action='store_true');build.add_argument('--unit-evidence')
    query=sub.add_parser('query');query.add_argument('--sql',required=True);query.add_argument('--publication-id')
    args=parser.parse_args();settings=load_settings(args.config)
    if args.command=='query':
        print(query_bulk_pilot(settings,args.sql,args.publication_id).to_json(orient='records',force_ascii=False,date_format='iso',indent=2))
        return
    if not args.legacy_run:parser.error('plan/run/build 需要显式 --legacy-run 缓存标识')
    if args.command=='build':
        evidence=Path(args.unit_evidence).resolve() if args.unit_evidence else None
        if args.write and evidence:
            folder=settings.reports/'bulk_unit_evidence';folder.mkdir(parents=True,exist_ok=True)
            saved=folder/(sha256(evidence)+'.json')
            if not saved.exists():
                with saved.open('xb') as handle:handle.write(evidence.read_bytes())
            if sha256(saved)!=sha256(evidence):raise ValueError('外部核验文件哈希不符')
            evidence=saved
        core,mart,report=build_bulk_pilot(settings,args.legacy_run,unit_evidence=evidence)
        plan=june_market_plan(core['universe'],report)
        result={'dry_run':not args.write,'quality':{k:v for k,v in report.items() if k not in ('inputs','input_profiles','return_version_checks')},
                'market_plan':{k:v for k,v in plan.items() if k not in ('symbols','price_tasks')}}
        if args.write:
            result['publication']=publish_bulk_pilot(settings,core,mart,report)
            plan['input_publication_id']=result['publication']['publication_id']
            plan_hash=hashlib.sha256(json.dumps(plan,sort_keys=True).encode()).hexdigest()
            destination=settings.reports/('june_market_plan_'+plan_hash+'.json')
            if destination.exists():
                if json.loads(destination.read_text(encoding='utf-8'))!=plan:raise ValueError('整月计划版本冲突')
            else:json_new(destination,plan)
            result['market_plan_path']=str(destination)
        print(json.dumps(result,ensure_ascii=False,indent=2));return
    tasks=pilot_plan(cached_calendar(settings,args.legacy_run))
    if args.command=='plan' or not args.write:
        result={'dry_run':True,'tasks':tasks,'task_count':len(tasks),'campaign_business_budget':30}
    else:
        result=run_pilot_tasks(settings,tasks,allow_http=args.allow_http_this_run,max_new_calls=args.max_new_calls)
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
