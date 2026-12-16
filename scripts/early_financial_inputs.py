"""Recover finance inputs from a hash-bound early monthly Core or a three-year history checkpoint."""
import argparse
import json

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.early_financial_inputs import Recovery, process_months
from quant_core.early_financial_release import publish_available
from quant_core.early_financial_live import consume_available, follow_history_worker
from quant_core.financial_filing_subjects import read
from quant_core.infra.artifacts import file_reference
from quant_core.replay_inputs import FrozenReader


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--month', help='Registered pilot month or a month present in the checkpoint')
    group.add_argument('--stage',type=int,choices=(2012,2015,2018))
    group.add_argument('--publish',action='store_true',help='Verify completed months and publish pending denominators')
    group.add_argument('--available',action='store_true',help='Consume new verified Core months and update the live workbench')
    group.add_argument('--follow-worker',type=int,metavar='PID',help='Consume releases from one running legacy history worker until exit')
    parser.add_argument('--checkpoint',help='Warehouse-relative immutable early_history_progress JSON')
    parser.add_argument('--sha256',help='Expected SHA-256 of the checkpoint')
    args=parse_command(parser)
    if bool(args.checkpoint)!=bool(args.sha256) or ((args.stage or args.publish or args.available) and not args.checkpoint):
        parser.error('阶段与自选月份使用 --checkpoint 和 --sha256 指定已验收版本')
    settings=load_settings()
    reader=FrozenReader(settings)
    ref=dict(path=args.checkpoint,sha256=args.sha256) if args.checkpoint else None
    if args.follow_worker:
        result=follow_history_worker(settings,args.follow_worker)
    elif args.available:
        result=consume_available(settings,ref)
    elif args.publish:
        result=publish_available(settings,ref)
    elif args.stage:
        result=process_months(settings,ref,args.stage)
    else:
        if ref:
            record=reader.json(ref)
            if record['kind']!='early_history_progress_v1':
                parser.error('需要行情进度 checkpoint')
            item=record['months'].get(args.month,{})
            core=item.get('core_reference') if item.get('state') in ('COMPLETED','REUSED') else None
        else:
            pins=read(PROJECT_ROOT/'config/selection_release_v1.json')
            pilots=[reader.json(r) for r in pins['early_months']]
            core=next((p['core'] for p in pilots if p['period']==args.month),None)
        if not core or core['period']!=args.month:
            parser.error('所选月份缺少已提交的 Core 证据')
        result=file_reference(settings,Recovery(settings).month(core))
    print(json.dumps(result,ensure_ascii=False),flush=True)
