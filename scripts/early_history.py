"""Register, resume and inspect the phased early-history extension against frozen seeds."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.early_history import checkpoint_months, make_plan, run_stage, status
from quant_core.history_plan import save_history_plan
from quant_core.infra.artifacts import file_reference
from quant_core.locking import exclusive_file_lock


def wait_for_worker(pid):
    import psutil
    worker = psutil.Process(pid)
    command = worker.cmdline()
    if 'run' not in command or not any(arg.replace('\\','/').endswith('scripts/early_history.py') for arg in command):
        raise ValueError('expected_active_early_history_worker')
    print('Waiting for previous history worker',pid,worker.create_time(),flush=True)
    while worker.is_running():
        try:
            worker.wait(timeout=60)
        except psutil.TimeoutExpired:
            continue


def run(settings,plan,requested):
    from quant_core.identity_alias import verify_alias
    from quant_core.early_history_acceptance import publish_acceptance
    from quant_core.early_history_live import publish_live
    from quant_core.early_history_quota import QUOTA
    from quant_core.early_open import certify_labels
    print('Plan',file_reference(settings,save_history_plan(settings,plan)),flush=True)
    stages = ('canaries','2018','2015','2012','joins') if requested=='all' else (requested,)
    results = []
    for stage in stages:
        result=run_stage(settings,plan,stage,verify_alias,wait_on_quota=requested in ('all','joins'))
        results.append(result)
        print(json.dumps(result,ensure_ascii=False),flush=True)
        if result['stop'] and result['stop'].split(':')[-1] in QUOTA|{'authentication'}:
            break
    jobs_complete = len(results)==len(stages) and all(r['complete'] for r in results)
    if requested in ('all','joins'):
        ref = certify_labels(settings,plan)
        live = publish_live(settings,plan,labels=ref)
        summary,receipt = publish_acceptance(settings,plan,requested,jobs_complete,ref,live)
        print(json.dumps({'acceptance':receipt,**summary},ensure_ascii=False),flush=True)
        return summary['complete']
    return jobs_complete


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('plan', 'run', 'status','checkpoint','open','labels','window','seam','live','follow-worker','verify','acceptance'))
    parser.add_argument('--period', help='target month for a complete early-history window')
    parser.add_argument('--worker-pid',type=int,help='PID of an existing historical collection worker')
    parser.add_argument('--after-worker-pid',type=int,help='take over after the identified legacy runner exits')
    parser.add_argument('--stage', choices=('canaries','2018','2015','2012','joins','all'), default='all')
    args = parse_command(parser, read_only=('plan', 'status', 'verify', 'acceptance'))
    settings = load_settings()
    plan = make_plan(settings)
    if args.action == 'plan':
        print(json.dumps({'plan':plan['history_id'], 'seed_months':list(plan['seeds']['months']),
                          'tasks':len(plan['tasks']), 'fingerprint':plan['fingerprint']}))
    elif args.action == 'status':
        print(json.dumps(status(settings, plan),ensure_ascii=False))
    elif args.action == 'checkpoint':
        print(json.dumps(checkpoint_months(settings,plan),ensure_ascii=False))
    elif args.action == 'open':
        from quant_core.early_open import certify_months
        print(json.dumps(certify_months(settings,plan),ensure_ascii=False))
    elif args.action == 'labels':
        from quant_core.early_open import certify_labels, labels_complete
        from quant_core.early_history_live import publish_live
        from quant_core.infra.publication import PublicationReader
        ref = certify_labels(settings,plan)
        print(json.dumps({'labels':ref,'live':publish_live(settings,plan,labels=ref)},ensure_ascii=False))
        labels = PublicationReader(settings).json(ref)
        raise SystemExit(0 if labels['complete'] and labels_complete(labels,plan) else 2)
    elif args.action == 'window':
        from quant_core.early_window import publish_window
        if not args.period:
            parser.error('window requires --period YYYY-MM')
        from quant_core.early_history_live import publish_live
        ref = publish_window(settings,args.period)
        print(json.dumps({'window':ref,'live':publish_live(settings,plan,window=ref)},ensure_ascii=False))
    elif args.action == 'live':
        from quant_core.early_history_live import publish_live
        print(json.dumps(publish_live(settings,plan),ensure_ascii=False))
    elif args.action=='follow-worker':
        from quant_core.early_history_live import follow_worker
        if not args.worker_pid:
            parser.error('follow-worker requires --worker-pid')
        print(json.dumps(follow_worker(settings,plan,args.worker_pid),ensure_ascii=False))
    elif args.action=='verify':
        from quant_core.early_open import verify_release
        print(json.dumps(verify_release(settings),ensure_ascii=False))
    elif args.action=='acceptance':
        from quant_core.early_history_acceptance import inspect_progress
        result = inspect_progress(settings,plan)
        print(json.dumps(result,ensure_ascii=False))
        raise SystemExit(0 if result['complete'] else 2)
    elif args.action == 'seam':
        from quant_core.early_window import publish_seam
        if not args.period:
            parser.error('seam requires the left month --period YYYY-MM')
        print(json.dumps(publish_seam(settings,args.period),ensure_ascii=False))
    else:
        scheduler_lock = settings.state/(plan['history_id']+'.scheduler.lock')
        if args.after_worker_pid:
            with exclusive_file_lock(scheduler_lock):
                wait_for_worker(args.after_worker_pid)
            # A long-running predecessor can outlive a code release. The next
            # writer always imports the installed version in a fresh process.
            cmd = [sys.executable,'-X','utf8','-u','-B',str(Path(__file__).resolve()),'run','--stage',args.stage,'--write']
            raise SystemExit(subprocess.run(cmd).returncode)
        with exclusive_file_lock(scheduler_lock):
            raise SystemExit(0 if run(settings,plan,args.stage) else 2)
