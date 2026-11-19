"""Consume accepted historical Core checkpoints one edge or mature return window at a time."""
import json
import os
import time

import pandas as pd

from .config import PROJECT_ROOT
from .early_history_live import load_live, register_window
from .early_history_quota import QUOTA
from .early_warmup import TARGETS as WARMUP_TARGETS
from .early_window import publish_window
from .lake import utc_now
from .locking import exclusive_file_lock
from .market_factor_store import update_pointer, write_object
from .market_month_comparison import compare_observed, remember_before, warmup_comparison
from .market_seams import collect, following, market_batch, read_index
from .request_control import RequestController


KIND = 'market_monthly_acceptance_v1'


def required_window(period, parts, core):
    """Count real sessions on contiguous accepted months. The producer checks the original calendars again."""
    required = [period]
    for direction, count in ((-1,20),(1,21)):
        cursor = pd.Period(period,freq='M')
        while count>0:
            cursor += direction
            month = str(cursor)
            if month not in parts or not core.get(month,{}).get('coverage_complete'):
                return [],'waiting_for_Core_'+month
            sessions = len(parts[month]['calendar'])
            if not sessions:
                raise ValueError('empty_accepted_month_calendar_'+month)
            required.append(month)
            count -= sessions
    return sorted(required),None


def label_months(sources, reader):
    months = set(sources['windows'])
    if sources.get('labels'):
        months.update(p for p,v in reader.json(sources['labels'])['months'].items() if v['state']=='COMPLETED')
    warmup = sources.get('warmup')
    if warmup:
        for period in WARMUP_TARGETS:
            window = sources['windows'].get(period)
            if not window or reader.json(window).get('warmup')!=warmup:
                months.discard(period)
    return months


def due(state,job):
    return state['failures'].get(job,{}).get('retry_at',0)<=time.time()


def update_label_queue(state,parts,core,present,completed,urgent,seams):
    ready,waiting = [],{}
    for period in sorted(present-completed,key=lambda p:(p not in urgent,p)):
        if not core[period]['coverage_complete']:
            waiting[period] = 'incomplete_target_Core'
            continue
        months,reason = required_window(period,parts,core)
        if not reason:
            reason = next(('waiting_for_seam_'+a+':'+b for a,b in zip(months,months[1:])
                           if a+':'+b not in seams),None)
        if reason:
            waiting[period] = reason
        else:
            ready.append(period)
    state.update(ready_labels=ready,waiting_labels=waiting,labels=sorted(completed),
                 priority_months=sorted(urgent-completed))


def accept_one(settings,state):
    reader,ref,market,core = market_batch(settings,include_february_seed=True)
    plan_ref = market['sources']['early_plan']
    plan = reader.json(plan_ref)
    if state.get('plan',plan_ref)!=plan_ref:
        raise ValueError('monthly_acceptance_plan_changed')
    pins = json.loads((PROJECT_ROOT/'config/early_history_release_v1.json').read_bytes())
    if pins['plan']!=plan_ref:
        raise ValueError('monthly_acceptance_open_plan_mismatch')
    live = load_live(reader,pins)
    expected = {j['period'] for j in plan['tasks'] if j['kind']=='month' and j['period']<'2021-01'}
    accepted_core = expected & live['open']['monthly'].keys()
    present = expected & core.keys()
    if not present<=accepted_core:
        raise ValueError('monthly_market_ahead_of_accepted_Core')
    arrived = present - set(state.get('market_months',state.get('core_months',present)))
    urgent = set(state.get('priority_months',[]))
    for p in arrived:
        urgent.update(str(pd.Period(p,freq='M')+i) for i in range(-2,3))
    warmup = market['sources'].get('warmup')
    if warmup:
        urgent.update(WARMUP_TARGETS)
    completed = expected & label_months(live['refs'] | {'warmup':warmup},reader)
    urgent = (urgent & present)-completed
    seams = read_index(reader,plan_ref,warmup=warmup)['seams']
    parts = market['months'] | market.get('context_months',{})
    missing_edges = [left for left in sorted(core) if following(left) in core
                     and left+':'+following(left) not in seams]
    for job in list(state['failures']):
        kind,_,period = job.partition(':')
        if ((kind=='labels' and period in completed)
                or (kind=='seam' and period+':'+following(period) in seams)):
            del state['failures'][job]
    state.update(plan=plan_ref,market=ref,inputs_checked_at=utc_now(),
                 core_months=sorted(accepted_core),missing_core=sorted(expected-accepted_core),
                 market_months=sorted(present),pending_market=sorted(accepted_core-present),
                 missing_edges=missing_edges)
    update_label_queue(state,parts,core,present,completed,urgent,seams)

    def publish_labels(period):
        state['job'] = 'labels:'+period
        window = publish_window(settings,period,verified_seams=seams)
        register_window(settings,plan,window)
        state['evidence'] = window
        update_label_queue(state,parts,core,present,completed|{period},urgent,seams)
        return 'progress'

    if warmup and market['sources'].get('warmup_seam'):
        for period in WARMUP_TARGETS:
            job = 'warmup_comparison:'+period
            if not due(state,job):
                continue
            state['job'] = job
            checked = warmup_comparison(reader,ref,market,period,publish=True)
            if checked:
                state['evidence'] = checked[0]
                return 'progress'
            state['failures'].pop(job,None)
        for period in WARMUP_TARGETS:
            if period in state['ready_labels'] and due(state,'labels:'+period):
                return publish_labels(period)
    for left in missing_edges:
        job = 'seam:'+left
        if not due(state,job) or (left!='2021-01' and state.get('quota_until',0)>time.time()):
            continue
        state['job'] = job
        right = following(left)
        if not market['months'][right]['proofs']:
            remember_before(reader,ref,right)
        batch = collect(settings,ref['sha256'],left)
        result = reader.json(batch)['outcomes'][left+':'+right]
        state['evidence'] = batch
        if result['state']=='blocked':
            reason = result['reason']
            if reason in QUOTA:
                state['quota_until'] = RequestController(settings).next_retry_at(reason)
            raise ValueError(reason)
        state['missing_edges'] = [p for p in missing_edges if p!=left]
        update_label_queue(state,parts,core,present,completed,urgent,seams|{left+':'+right:result['seam']})
        return 'progress'
    for month in sorted(present):
        job = 'compare:'+month
        if not due(state,job):
            continue
        state['job'] = job
        checked = compare_observed(reader,ref,market['months'][month])
        if checked:
            state['evidence'] = checked
            return 'progress'
        state['failures'].pop(job,None)
    for period in state['ready_labels']:
        job = 'labels:'+period
        if warmup and period in WARMUP_TARGETS and not market['sources'].get('warmup_seam'):
            continue
        if not due(state,job):
            continue
        return publish_labels(period)
    state.pop('job',None)
    visible = label_months(market['sources'],reader)
    complete = expected==present and expected<=visible and not missing_edges and not state['failures']
    return 'complete' if complete else 'waiting'


def run_once(settings):
    root = settings.reports/KIND
    path = root/'status.json'
    with exclusive_file_lock(root/'step.lock',timeout=5):
        state = json.loads(path.read_bytes()) if path.is_file() else dict(kind=KIND,failures={})
        state.pop('job',None)
        state.pop('evidence',None)
        try:
            outcome = accept_one(settings,state)
        except Exception as exc:
            job = state.get('job','checkpoint')
            error = dict(job=job,at=utc_now(),market=state.get('market'),evidence=state.get('evidence'),
                         error=type(exc).__name__,reason=str(exc)[:500])
            receipt = write_object(settings,root/'failures',error)
            attempts = state['failures'].get(job,{}).get('attempts',0)+1
            state['failures'][job] = dict(receipt=receipt,attempts=attempts,
                                         retry_at=time.time()+min(1800,30*2**min(attempts-1,6)))
            outcome = 'retry'
            print(job,error['reason'],flush=True)
        else:
            state['failures'].pop('checkpoint',None)
            if 'job' in state and outcome=='progress':
                state['failures'].pop(state['job'],None)
        state.update(state=outcome,at=utc_now(),pid=os.getpid())
        update_pointer(path,state)
        return state
