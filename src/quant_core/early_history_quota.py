"""Resume only quota-bound historical jobs on the existing account's charging clock."""
from datetime import datetime
import time

import duckdb

from .bulk_month import month_settings
from .market_month import read_json_reference
from .request_control import BILLING_TIMEZONE, RequestController


QUOTA = {'client_daily_limit','client_cooldown','client_rate_limit','rate_limit'}


def recorded_retry(settings,plan,job,record):
    """A retry-window wait is allowed only with the original task's quota category."""
    if job.startswith('month:') and record['payload'].get('bootstrap'):
        parent = read_json_reference(settings,record['payload']['bootstrap'])
        catalog = month_settings(settings,parent).catalog
    elif job.startswith('bridge:'):
        right = job.split(':')[-1]
        month = next(t for t in plan['tasks'] if t['job_id']=='month:'+right)
        campaign = month['campaign']
        catalog = (settings.state/'bridge_jobs'/plan['history_id']/(campaign+'.duckdb')
                   if month['reuse'] else settings.state/(campaign+'.duckdb'))
    else:
        return []
    if not catalog.exists():
        return []
    with duckdb.connect(str(catalog),read_only=True) as con:
        if not con.execute("SELECT count(*) FROM information_schema.tables WHERE table_name='download_tasks'").fetchone()[0]:
            return []
        return con.execute("""SELECT category,retry_at,status FROM download_tasks WHERE
                              status IN ('RETRY','FAILED') AND raw_batch_id IS NULL""").fetchall()


def quota_deadline(settings,plan,job,record,control):
    reason = str(record['reason'] or '').removeprefix('alias_evidence_unresolved:')
    if reason not in QUOTA | {'retry_window'}:
        return None
    tasks = recorded_retry(settings,plan,job,record)
    if any(status=='FAILED' and kind==reason for kind,_,status in tasks):
        return None
    waiting = [(kind,datetime.fromisoformat(at).timestamp()) for kind,at,status in tasks if status=='RETRY' and at]
    if reason=='retry_window':
        if not waiting or any(kind not in QUOTA for kind,_ in waiting):
            return None
        return max(stamp for _,stamp in waiting)
    same = [stamp for kind,stamp in waiting if kind==reason]
    if same and reason=='client_daily_limit':
        # A restarted process may encounter yesterday's unconsumed retry. Its
        # persisted midnight remains authoritative even if today's date changed.
        return max(same)
    return max([control.next_retry_at(reason),*same])


def wait_until(deadline,*,clock=time.time,sleep=time.sleep):
    remaining = deadline-clock()
    if remaining>86401:
        raise ValueError('quota_wait_exceeds_one_billing_day')
    print('Resume quota-bound job at',datetime.fromtimestamp(deadline,BILLING_TIMEZONE).isoformat(),flush=True)
    while remaining>0:
        sleep(min(60.,remaining))
        remaining = deadline-clock()


def run_with_quota(settings,plan,job,run,enabled,*,controller=None,wait=wait_until):
    last_deadline = None
    empty_retries = 0
    while True:
        result = run()
        record = result['jobs'][job]
        if not enabled or record['state']!='PENDING' or record['reason'] not in QUOTA | {'retry_window'}:
            return result
        controller = controller or RequestController(settings)
        due = quota_deadline(settings,plan,job,record,controller)
        empty_retries = empty_retries+1 if not result.get('new_business_calls') else 0
        if due is None or due==last_deadline or empty_retries>3:
            return result
        wait(due)
        last_deadline = due
