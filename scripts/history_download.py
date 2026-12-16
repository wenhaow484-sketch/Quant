"""多年清单及持久用量统计；默认dry-run，--write按明确任务范围执行。"""
import json
from pathlib import Path

import _bootstrap
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.config import load_settings
from quant_core.history_plan import make_history_plan,save_history_plan,validate_history_plan
from quant_core.history_runner import open_history,run_history,history_catalog,validate_pool,resume_history
from quant_core.bulk_month import load_month_plan
from quant_core.cross_storage import core_reference
from quant_core.infra.artifacts import file_reference, read_json_reference
from quant_core.collection_budget import add_collection_arguments


def main():
    parser=ExplicitArgumentParser(description=__doc__);parser.add_argument('--config')
    sub=parser.add_subparsers(dest='command',required=True)
    plan=sub.add_parser('plan');plan.add_argument('--seeds',required=True);plan.add_argument('--start',default='2021-01');plan.add_argument('--end',default='2026-10')
    plan.add_argument('--global-budget',type=int,default=7000,help='历史格式的规划参考数，不限制累计调用')
    plan.add_argument('--month-budget',type=int,default=100,help='历史格式的月度参考数，不限制月调用');plan.add_argument('--version',type=int,default=1);plan.add_argument('--write',action='store_true')
    run=sub.add_parser('run');run.add_argument('--job',action='append',default=[]);run.add_argument('--pilot')
    run.add_argument('--all-jobs','--all-range-authorized',dest='all_range_authorized',action='store_true',help='明确选择整份冻结任务清单，避免误运行')
    add_collection_arguments(run);run.add_argument('--write',action='store_true')
    run.add_argument('--post-open',action='store_true',help='仅尚未冻结发现计划的新月，持久绑定后复权open+close字段；不迁移已发布月')
    sub.add_parser('status')
    resume=sub.add_parser('resume');resume.add_argument('--job',required=True);resume.add_argument('--retry-task');resume.add_argument('--identity-resolution');resume.add_argument('--write',action='store_true')
    adopt=sub.add_parser('adopt');adopt.add_argument('--period',required=True);adopt.add_argument('--price-plan',required=True);adopt.add_argument('--publication-id',required=True);adopt.add_argument('--reason',required=True);adopt.add_argument('--write',action='store_true')
    for command in (run,resume,adopt,sub.choices['status']):command.add_argument('--plan',required=True)
    args=parser.parse_args();settings=load_settings(args.config)
    if args.command=='plan':
        seeds=read_json_reference(settings,file_reference(settings,Path(args.seeds)))
        value=make_history_plan(settings,seeds,start=args.start,end=args.end,global_budget=args.global_budget,month_budget=args.month_budget,version=args.version)
        result={'dry_run':not args.write,'history_id':value['history_id'],'tasks':len(value['tasks']),'forecast':value['forecast'],
            'global_budget':value['global_budget'],'execution_authorized':False}
        if args.write:result['plan_path']=str(save_history_plan(settings,value))
    else:
        value=read_json_reference(settings,file_reference(settings,Path(args.plan)))
        validate_history_plan(settings,value)
        if args.command=='run':
            jobs=args.job or (value['pilots'][args.pilot]['jobs'] if args.pilot else None)
            if args.max_new_calls!=0 and not jobs and not args.all_range_authorized:raise ValueError('请选择--pilot/--job或--all-jobs明确执行范围')
            result={'dry_run':True,'selected_jobs':jobs,'new_business_calls':0}
            if args.write:result=run_history(settings,value,selected_jobs=jobs,max_new_calls=args.max_new_calls,
                authorize_new_requests=args.authorize_new_requests,allow_http=args.allow_http_this_run,post_open=args.post_open)
        elif args.command=='status':
            import duckdb
            path=history_catalog(settings,value)
            if not path.exists():result={'initialized':False,'new_business_calls':0,'tasks':value['tasks']}
            else:
                with duckdb.connect(str(path),read_only=True) as con:
                    rows=con.execute('SELECT job_id,state,reason FROM history_jobs ORDER BY job_id').fetchall()
                    used=con.execute('SELECT count(*) FROM collection_calls WHERE history_id=?',[value['history_id']]).fetchone()[0]
                result={'global_used':used,'global_budget':value['global_budget'],'budget_enforced':False,'jobs':rows}
        elif not args.write:result={'dry_run':True,'command':args.command,'new_business_calls':0}
        elif args.command=='resume':result=resume_history(settings,value,args.job,retry_task=args.retry_task,
            identity_resolution=file_reference(settings,Path(args.identity_resolution)) if args.identity_resolution else None)
        else:
            with open_history(settings,value) as store:
                parent,pool=load_month_plan(settings,args.price_plan);validate_pool(settings,parent,pool)
                selection={'core_reference':core_reference(settings,parent,args.publication_id),'price_plan':file_reference(settings,Path(args.price_plan))}
                result={'invalidated_jobs':store.revise(args.period,selection,reason=args.reason)}
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
