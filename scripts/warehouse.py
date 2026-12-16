"""新仓库 CLI：默认只显示计划，--write 才访问API及写入新目录。"""
import json
import sys
import _bootstrap
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.config import load_settings
from quant_core.pipeline import run_sample, sample_plan, validate_plan
from quant_core.lake import query
from quant_core.request_control import add_transport_arguments


def main():
    parser=ExplicitArgumentParser(description=__doc__)
    parser.add_argument("--config")
    sub=parser.add_subparsers(dest="command",required=True)
    sample=sub.add_parser("sample")
    sample.add_argument("--plan")
    sample.add_argument("--write",action="store_true")
    sample.add_argument("--refresh",action="store_true")
    add_transport_arguments(sample,legacy_flag='--allow-http-once',dest='allow_http_once')
    sql=sub.add_parser("query")
    sql.add_argument("--snapshot")
    sql.add_argument("--sql",default="SELECT count(*) AS candidate_rows FROM candidate.daily_prices")
    args=parser.parse_args()
    try:
        settings=load_settings(args.config)
        if args.command=="query":
            print(query(settings,args.sql,args.snapshot).to_json(orient="records",date_format="iso"))
            return 0
        plan=sample_plan() if not args.plan else json.loads(open(args.plan,encoding="utf-8").read())
        validate_plan(plan)
        if not args.write:
            print(json.dumps({"dry_run":True,"requests":len(plan),"symbols":sorted({i['params']['symbol'] for i in plan if 'symbol' in i['params']}),"plan":plan},ensure_ascii=False,indent=2))
            return 0
        result=run_sample(settings,plan,refresh=args.refresh,allow_http=args.allow_http_once)
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0
    except Exception as exc:
        # 不打印配置行、SDK原文和供应商响应，避免意外泄漏凭据。
        print(json.dumps({"status":"ERROR","exception_type":type(exc).__name__},ensure_ascii=False))
        return 2


if __name__=="__main__":
    raise SystemExit(main())
