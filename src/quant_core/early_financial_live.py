"""Single consumer for committed early history months, with an atomic workbench pointer."""
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time
from uuid import uuid4
import duckdb

from .config import PROJECT_ROOT
from .early_financial_inputs import Recovery
from .early_financial_release import publish_available
from .lake import json_new, utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference, immutable_report
from .published_experiments import PublicationReader


def live_root(settings,anchor):
    return settings.reports/'early_financial_live_v2'/anchor['sha256'][:24]


def current(reader,anchor):
    base=reader.json(anchor)
    path=live_root(reader.settings,anchor)/'current.json'
    if not path.exists():
        return base,{},anchor
    ref=json.loads(path.read_bytes())
    event=reader.json(ref)
    if event['kind']!='early_financial_live_v2' or event['anchor']!=anchor:
        raise ValueError('early_financial_live_version_conflict')
    report=reader.json(event['release'])
    if (report['history_plan_fingerprint']!=base['history_plan_fingerprint'] or
            report['implementation']!=base['implementation'] or
            any(report['months'].get(m)!=v for m,v in base['months'].items())):
        raise ValueError('early_financial_live_scope_conflict')
    return report,event['failures'],event['release']


def update_current(settings,root,anchor,release,failures):
    entry=dict(kind='early_financial_live_v2',anchor=anchor,release=release,failures=failures)
    ref=file_reference(settings,immutable_report(settings,'early_financial_live',entry))
    path=root/'current.json'
    if path.exists() and json.loads(path.read_bytes())==ref:
        return
    with NamedTemporaryFile(mode='w',encoding='utf8',dir=root,delete=False) as f:
        json.dump(ref,f)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.replace(f.name,path)
    finally:
        Path(f.name).unlink(missing_ok=True)


def reason(exc):
    message=getattr(exc,'category',None) or str(exc)
    return message if len(message)<=100 and message.isascii() and message.replace('_','').isalnum() else type(exc).__name__


def consume_available(settings,progress_ref):
    """Queue one verified checkpoint, drain new months once, and retain failures without hiding progress."""
    reader=PublicationReader(settings)
    anchor=json.loads((PROJECT_ROOT/'config/early_financial_release_v2.json').read_bytes())
    base=reader.json(anchor)
    checkpoint=reader.json(progress_ref)
    if (checkpoint['kind']!='early_history_progress_v1' or checkpoint['research_ready'] is not False or
            checkpoint['plan_fingerprint']!=base['history_plan_fingerprint'] or checkpoint['history_id']!=base['history_id']):
        raise ValueError('early_financial_live_history_plan_changed')
    root=live_root(settings,anchor)
    queue=root/'queue'
    queue.mkdir(parents=True,exist_ok=True)
    request=queue/(progress_ref['sha256']+'.json')
    try:
        json_new(request,progress_ref)
    except FileExistsError:
        if json.loads(request.read_bytes())!=progress_ref:
            raise ValueError('early_financial_queue_input_conflict')
    # A concurrent publisher has already recorded this request. Its worker drains queued checkpoints.
    lock=exclusive_file_lock(root/'consumer.lock')
    try:
        lock.__enter__()
    except RuntimeError as exc:
        if str(exc)!='另一个写入进程持有此锁':
            raise
        return dict(state='queued',checkpoint=progress_ref)
    try:
        report,failures,released=current(reader,anchor)
        update_current(settings,root,anchor,released,failures)
        worker=None
        seen=set()
        while True:
            candidates=[]
            for path in queue.glob('*.json'):
                if path.name in seen or len(path.stem)!=64 or any(c not in '0123456789abcdef' for c in path.stem):
                    continue
                seen.add(path.name)
                ref=json.loads(path.read_bytes())
                snapshot=reader.json(ref)
                if (path.stem!=ref['sha256'] or snapshot['plan_fingerprint']!=base['history_plan_fingerprint']
                        or snapshot['history_id']!=base['history_id']):
                    raise ValueError('early_financial_queue_version_conflict')
                candidates.append((len(snapshot['months']),path.stat().st_mtime_ns,ref,snapshot))
            if not candidates:
                break
            for _,__,ref,snapshot in sorted(candidates,key=lambda it:it[:2],reverse=True):
                cores={m:row['core_reference'] for m,row in snapshot['months'].items()
                       if '2012-01'<=m<='2020-12' and row['state'] in ('REUSED','COMPLETED')}
                prior=reader.json(report['history'])
                if any(cores[m]!=prior['months'][m]['core_reference'] for m in report['months'] if m in cores):
                    raise ValueError('early_financial_accepted_core_changed')
                if not set(report['months'])<=cores.keys():
                    continue
                needed=sorted(set(cores)-set(report['months']))
                if not needed:
                    continue
                for month in needed:
                    try:
                        worker=worker or Recovery(settings)
                        if worker.code!=base['implementation']:
                            raise ValueError('register_new_early_financial_method_before_use')
                        worker.month(cores[month])
                        failures.pop(month,None)
                    except (OSError,ValueError,RuntimeError,AssertionError,duckdb.Error) as exc:
                        detail=reason(exc)
                        failure=root/(uuid4().hex+'.json')
                        json_new(failure,dict(month=month,at=utc_now(),checkpoint=ref,core=cores[month]['manifest'],reason=detail))
                        failures[month]=file_reference(settings,failure)
                    released=publish_available(settings,ref)
                    update_current(settings,root,anchor,released,failures)
                    if month in failures and any(s in reader.json(failures[month])['reason']
                            for s in ('daily_limit','authentication','cooldown','rate_limit')):
                        return dict(state='source_blocked',release=released,failures=failures)
                report=reader.json(released)
                break
        return dict(state='partial' if failures else 'caught_up',release=released,failures=failures)
    finally:
        lock.__exit__(None,None,None)


def follow_history_worker(settings,pid):
    """Consume price publications from one already-running pre-integration history process."""
    import psutil
    from .early_history import checkpoint_months, make_plan
    from .early_history_live import live_path
    worker=psutil.Process(pid)
    args=worker.cmdline()
    if 'run' not in args or not any(arg.replace('\\','/').endswith('scripts/early_history.py') for arg in args):
        raise ValueError('expected_active_early_history_worker')
    plan=make_plan(settings)
    market_pin=json.loads((PROJECT_ROOT/'config/early_history_release_v1.json').read_bytes())
    reader=PublicationReader(settings)
    if reader.json(market_pin['plan'])!=plan:
        raise ValueError('early_financial_history_plan_not_registered')
    anchor=json.loads((PROJECT_ROOT/'config/early_financial_release_v2.json').read_bytes())
    pointer=live_path(settings,plan)
    last=None
    with exclusive_file_lock(live_root(settings,anchor)/'observer.lock'):
        while worker.is_running():
            if pointer.exists():
                event=reader.json(json.loads(pointer.read_bytes()))
                if event['kind']!='early_history_live_v1' or event['plan']!=market_pin['plan']:
                    raise ValueError('unexpected_early_history_live_source')
                progress=event['refs']['progress']
            else:
                progress=reader.json(anchor)['history']
            if progress!=last:
                result=consume_available(settings,progress)
                print('Financial checkpoint',progress['sha256'],result['state'],flush=True)
                last=progress
            time.sleep(30)
        # The price publisher and this observer can see process exit in either order.
        return consume_available(settings,checkpoint_months(settings,plan))
