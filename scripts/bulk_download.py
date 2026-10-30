"""七股/容量旧入口及独立六月月执行器；默认规划或只复用缓存。"""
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
from quant_core.bulk_capacity import CAPACITY_SIZES, capacity_plan, load_capacity_pool
from quant_core.bulk_capacity_runner import run_capacity
from quant_core.bulk_capacity_report import collect_capacity_evidence
from quant_core.bulk_month import (prepare_month_plan, save_month_plan, load_month_plan, fingerprint, supersede_month_plan)
from quant_core.bulk_month_runner import run_month
from quant_core.bulk_month_dataset import build_month_candidate
from quant_core.bulk_month_storage import publish_month_candidate, query_month_candidate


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
    capacity_plan_parser=sub.add_parser('capacity-plan')
    capacity_plan_parser.add_argument('--max-batch-size',type=int,choices=CAPACITY_SIZES,default=1000)
    capacity_run=sub.add_parser('capacity-run')
    capacity_run.add_argument('--write',action='store_true')
    capacity_run.add_argument('--allow-http-this-run',action='store_true')
    capacity_run.add_argument('--max-new-calls',type=int,default=30)
    capacity_run.add_argument('--max-batch-size',type=int,choices=CAPACITY_SIZES,default=1000)
    capacity_report=sub.add_parser('capacity-report')
    capacity_report.add_argument('--write',action='store_true')
    month_plan = sub.add_parser('month-plan')
    month_plan.add_argument('--capacity-evidence', required=True)
    month_plan.add_argument('--write', action='store_true')
    month_run = sub.add_parser('month-run')
    month_run.add_argument('--plan', required=True)
    month_run.add_argument('--write', action='store_true')
    month_run.add_argument('--max-new-calls', type=int, default=0)
    month_run.add_argument('--authorize-new-requests', action='store_true')
    month_run.add_argument('--allow-http-this-run', action='store_true')
    month_build = sub.add_parser('month-build')
    month_build.add_argument('--plan', required=True)
    month_build.add_argument('--write-report', action='store_true')
    month_build.add_argument('--write', action='store_true')
    month_query = sub.add_parser('month-query')
    month_query.add_argument('--sql', required=True)
    month_query.add_argument('--publication-id')
    month_query.add_argument('--plan')
    month_derive = sub.add_parser('month-derive')
    month_derive.add_argument('--prior-plan', required=True)
    month_derive.add_argument('--pool-review', required=True)
    month_derive.add_argument('--business-budget', type=int, default=100)
    month_derive.add_argument('--write', action='store_true')
    args=parser.parse_args();settings=load_settings(args.config)
    if args.command == 'month-derive':
        plan = supersede_month_plan(settings,args.prior_plan,args.pool_review,budget=args.business_budget)
        result = {k:plan[k] for k in ('campaign','budget','fingerprint','supersedes','business_budget','pool_review')}
        result['dry_run'] = not args.write
        if args.write:result['plan_path'] = str(save_month_plan(settings,plan))
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return
    if args.command == 'month-query':
        scope = load_month_plan(settings,args.plan)[0] if args.plan else None
        print(query_month_candidate(settings, args.sql, args.publication_id,plan=scope).to_json(
            orient='records', force_ascii=False, date_format='iso', indent=2))
        return
    if args.command == 'month-plan':
        if not args.legacy_run:
            parser.error('month-plan需要显式 --legacy-run 日历缓存标识')
        plan = prepare_month_plan(settings, args.capacity_evidence, args.legacy_run)
        result = {'dry_run': not args.write, 'campaign': plan['campaign'], 'budget': plan['budget'],
                  'fingerprint': plan['fingerprint'], 'historical_stock_count': plan['historical_stock_count'],
                  'expected_security_days': plan['expected_security_days'],
                  'cached_price_symbols': len(plan['cached_price_symbols']),
                  'remaining_price_symbols': len(plan['remaining_price_symbols']),
                  'business_budget': plan['business_budget'], 'cache_batches': [r['record']['batch_id'] for r in plan['reuse']],
                  'execution_authorized': False, 'research_ready': False,
                  'requests': [{'task_id': t['task_id'], 'method': t['method'], 'role': plan['roles'][t['task_id']],
                                'symbol_count': len(t['params'].get('symbol', [])),
                                'start_date': t['params']['start_date'], 'end_date': t['params']['end_date']}
                               for t in plan['tasks']]}
        if args.write:
            result['plan_path'] = str(save_month_plan(settings, plan))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.command in ('month-run', 'month-build'):
        plan, pool = load_month_plan(settings, args.plan)
        if args.command == 'month-run':
            if not args.write:
                result = {'dry_run': True, 'campaign': plan['campaign'], 'plan_fingerprint': plan['fingerprint'],
                          'new_business_calls': 0, 'business_budget': plan['business_budget'], 'research_ready': False}
            else:
                result = run_month(settings, plan, pool, max_new_calls=args.max_new_calls,
                    authorize_new_requests=args.authorize_new_requests, allow_http=args.allow_http_this_run,
                    on_progress=lambda event: print(json.dumps(event, ensure_ascii=False), flush=True))
        else:
            tables, report = build_month_candidate(settings, plan, pool)
            result = {k: v for k, v in report.items() if k not in
                      ('missing_keys','outside_candidate_keys','task_profiles','raw_quality','inputs','unexplained_missing_keys')}
            result['dry_run'] = not args.write
            if args.write_report or args.write:
                destination = settings.reports / ('june_month_coverage_' + fingerprint(report) + '.json')
                if destination.exists():
                    if json.loads(destination.read_text(encoding='utf-8')) != report:
                        raise ValueError('六月覆盖率报告指纹冲突')
                else:
                    json_new(destination, report)
                result['coverage_report'] = str(destination)
            if args.write:
                if report['structural_pass']:
                    result['publication'] = publish_month_candidate(settings, tables, report)
                else:
                    result['publication_blocked'] = True
                    print(json.dumps(result, ensure_ascii=False, indent=2))
                    raise SystemExit(2)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.command=='capacity-report':
        report=collect_capacity_evidence(settings)
        paths={}
        if args.write:
            digest=hashlib.sha256(json.dumps(report,sort_keys=True).encode()).hexdigest()
            destination=settings.reports/('bulk_capacity_evidence_'+digest+'.json')
            if destination.exists():
                if json.loads(destination.read_text(encoding='utf-8'))!=report:raise ValueError('容量报告指纹冲突')
            else:json_new(destination,report)
            paths['evidence_report']=str(destination)
        summary={k:report[k] for k in ('campaign','budget','used_business_calls','saved_business_responses','failed_attempts',
            'success_rate_observed','remaining_business_budget','maximum_complete_batch_tested','largest_batch_repeated_consistently','checks','forecast')}
        summary.update(paths)
        print(json.dumps(summary,ensure_ascii=False,indent=2));return
    if args.command in ('capacity-plan','capacity-run'):
        sizes=tuple(n for n in CAPACITY_SIZES if n<=args.max_batch_size)
        if args.command=='capacity-plan' or not args.write:
            pool,source=load_capacity_pool(settings)
            plan=capacity_plan(pool,source,sizes=sizes)
            result={'dry_run':True,'campaign':plan['campaign'],'budget':plan['budget'],'sizes':plan['sizes'],
                    'task_count':len(plan['tasks']),'fingerprint':plan['fingerprint'],
                    'full_month_price_execution_authorized':False,'research_ready':False}
        else:
            result=run_capacity(settings,sizes=sizes,allow_http=args.allow_http_this_run,max_new_calls=args.max_new_calls,
                on_progress=lambda value:print(json.dumps(value,ensure_ascii=False),flush=True))
        print(json.dumps(result,ensure_ascii=False,indent=2));return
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
