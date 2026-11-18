"""Reconcile market publications and financial coverage against the registered early history plan."""
from collections import Counter
from datetime import datetime,timedelta
import json
import time

import pandas as pd

from .config import PROJECT_ROOT
from .early_financial_live import current
from .early_history_quota import QUOTA, wait_until
from .early_open import labels_complete
from .market_month import file_reference, immutable_report
from .published_experiments import PublicationReader
from .request_control import BILLING_TIMEZONE,RequestController


def acceptance(plan,stage,stages_done,labels,financial,failures):
    expected = {str(m) for m in pd.period_range('2012-01','2020-12',freq='M')}
    completed = {m for m,row in labels['months'].items() if row['state']=='COMPLETED'}
    market = bool(stages_done and labels.get('complete') and labels_complete(labels,plan))
    finance = (financial['history_plan_fingerprint']==plan['fingerprint'] and
               financial['history_id']==plan['history_id'] and set(financial['months'])==expected and not failures)
    missing = {str(h):Counter() for h in (5,10,20)}
    for month in completed:
        for h,summary in labels['months'][month]['horizons'].items():
            missing[h].update({k:v for k,v in summary['status_counts'].items() if k!='ok_post_open_price_return'})
    return dict(kind='early_history_acceptance_v1',stage=stage,plan_fingerprint=plan['fingerprint'],
                expected_months=len(expected),market_complete=market,finance_complete=finance,
                complete=market and (finance or stage=='joins'),missing_label_months=sorted(expected-completed),
                missing_financial_months=sorted(expected-set(financial['months'])),finance_failures=failures,
                label_missing_reasons={h:dict(c) for h,c in missing.items()},research_ready=False,
                prospective_status='only_actual_predecision_receipts_and_mature_labels_are_prospective')


def verify_finance_bindings(reader,result,market_core,financial):
    if result['finance_complete']:
        for period,row in financial['months'].items():
            deps = reader.json(row['manifest'])['dependencies']
            core = market_core.get(period,{}).get('base_core')
            if not core or deps['core']!=core['manifest'] or deps['quality']!=core['quality']:
                raise ValueError('early_financial_month_bound_to_other_market_Core')


def finish_quota_bound_finance(settings,reader,pin,progress,*,wait=wait_until):
    from .early_financial_live import consume_available
    previous_count,empty_retries = -1,0
    queued_since = time.monotonic()
    while True:
        financial,failures,ref = current(reader,pin)
        if not failures:
            if len(financial['months'])<108 and time.monotonic()-queued_since<86400:
                response = consume_available(settings,progress)
                if response['state']=='queued':
                    time.sleep(30)
                    continue
                if response['state']=='source_blocked':
                    continue
                return current(reader,pin)
            return financial,failures,ref
        receipts = [reader.json(item) for item in failures.values()]
        categories = [r['reason'].removeprefix('financial_request_incomplete_') for r in receipts]
        if not set(categories)<=QUOTA:
            return financial,failures,ref
        completed = len(financial['months'])
        empty_retries = empty_retries+1 if completed==previous_count else 0
        if empty_retries>=3:
            return financial,failures,ref
        controller = RequestController(settings)
        deadlines = []
        for category,receipt in zip(categories,receipts):
            deadline = controller.next_retry_at(category)
            if category=='client_daily_limit':
                failed = datetime.fromisoformat(receipt['at']).astimezone(BILLING_TIMEZONE)
                deadline = (failed+timedelta(days=1)).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
            deadlines.append(deadline)
        wait(max(deadlines))
        consume_available(settings,progress)
        previous_count = completed


def publish_acceptance(settings,plan,stage,stages_done,label_ref,live):
    reader = PublicationReader(settings)
    labels = reader.json(label_ref)
    pin = json.loads((PROJECT_ROOT/'config/early_financial_release_v2.json').read_bytes())
    if stage=='all' and stages_done and labels.get('complete') and labels_complete(labels,plan):
        progress = reader.json(live)['refs']['progress']
        financial,failures,finance_ref = finish_quota_bound_finance(settings,reader,pin,progress)
    else:
        financial,failures,finance_ref = current(reader,pin)
    result = acceptance(plan,stage,stages_done,labels,financial,failures)
    verify_finance_bindings(reader,result,reader.json(labels['open_publication'])['monthly'],financial)
    result.update(labels=label_ref,market_release=live,financial_release=finance_ref)
    return result,file_reference(settings,immutable_report(settings,'early_history_acceptance',result))


def inspect_progress(settings,plan):
    """Inspect committed receipts while the historical scheduler holds its own catalog."""
    from .early_history_live import load_live
    reader = PublicationReader(settings)
    frozen = json.loads((PROJECT_ROOT/'config/early_history_release_v1.json').read_bytes())
    data = load_live(reader,frozen)
    finance_pin = json.loads((PROJECT_ROOT/'config/early_financial_release_v2.json').read_bytes())
    financial,failures,finance_ref = current(reader,finance_pin)
    labels = data['labels']
    if labels is None:
        labels = dict(plan=plan['fingerprint'],complete=False,months={})
    labels = dict(labels,months=dict(labels['months']))
    for period,sample in data['windows'].items():
        if labels['months'].get(period,{}).get('state')!='COMPLETED':
            labels['months'][period] = dict(state='COMPLETED',open_mart=sample['labels'],security_days=sample['rows'],
                                         horizons=sample['statistics'])
    result = acceptance(plan,'all',True,labels,financial,failures)
    verify_finance_bindings(reader,result,data['open']['monthly'],financial)
    return result|dict(source='published_progress',core_months=sorted(m for m in data['progress']['months'] if m<'2021-01'),
                       references=data['refs'],financial_release=finance_ref)
