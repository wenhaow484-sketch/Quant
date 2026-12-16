"""Explicit local research workflow. No collection, training, backtest or network."""
import argparse
import json
from pathlib import Path
from unittest.mock import patch
import _bootstrap
from quant_core.infra.cli import parse_command

from quant_core.config import load_settings
from quant_core.factor_diagnostics import make_request, read_diagnostic, run_diagnostic
from quant_core.published_experiments import research_sources
from quant_core.research_workflow import WorkflowStore, import_payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('sources')
    command = sub.add_parser('import')
    command.add_argument('--proposal', type=Path, required=True)
    for name in ('export','inspect'):
        command = sub.add_parser(name)
        command.add_argument('--research-id', required=True)
    command = sub.add_parser('diagnose')
    command.add_argument('--research-id', required=True)
    command.add_argument('--source', choices=list(research_sources()), required=True)
    command.add_argument('--factor', action='append', required=True)
    command.add_argument('--start', required=True)
    command.add_argument('--end', required=True)
    command.add_argument('--stage', choices=['validation','diagnostic'], default='diagnostic')
    command = sub.add_parser('report')
    command.add_argument('--job-id', required=True)
    args = parse_command(parser, read_only=('sources', 'inspect', 'export', 'report'))
    settings = load_settings()
    store = WorkflowStore(_bootstrap.PROJECT_ROOT, settings.data_root)
    with patch('socket.socket.connect', side_effect=RuntimeError('研究工作流禁止网络连接')), \
         patch('socket.socket.connect_ex', side_effect=RuntimeError('研究工作流禁止网络连接')):
        if args.action == 'sources':
            result = research_sources()
        elif args.action == 'import':
            if args.proposal.stat().st_size > 100_000:
                raise ValueError('提案文件超过100KB')
            proposal = import_payload(json.loads(args.proposal.read_text(encoding='utf-8-sig')))
            result = dict(research_id=store.save(proposal), status='saved_not_preregistered')
        elif args.action == 'export':
            result = store.export(args.research_id)
        elif args.action == 'inspect':
            result = dict(task=store.task(args.research_id), jobs=store.jobs(args.research_id))
        elif args.action == 'diagnose':
            request = make_request(args.source,args.factor,args.start,args.end,args.stage)
            job = run_diagnostic(settings,store,args.research_id,request,progress=lambda message:print(message,flush=True))
            result = {k:job[k] for k in ('job_id','state','stage','reason','result')}
        else:
            job = next((j for j in store.jobs() if j['job_id'] == args.job_id), None)
            if job is None:
                raise ValueError('任务不存在')
            report, _ = read_diagnostic(store,job,settings=settings)
            result = {k:report[k] for k in ('kind','generated_at','summary','source','scope','interpretation')}
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    if args.action == 'diagnose' and result['state'] != 'complete':
        raise SystemExit(2)


if __name__ == '__main__':
    main()
