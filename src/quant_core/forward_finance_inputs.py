"""Receive dated market caps and statement versions for the actual momentum population."""
from collections import Counter
from dataclasses import replace
from itertools import batched
from uuid import uuid4

import duckdb
import pandas as pd

from .financial_collection import multiset, normalized, report_task
from .financial_fields import KEYS, NATIVE
from .forward_campaign import campaign_status, close_available, opening, registered, window
from .forward_inputs import receive_population
from .lab_data import save_frame, save_json
from .infra.artifacts import json_new
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .prediction_archive import actual_now, aware
from .infra.publication import PublicationReader
from .reference_data import collect
from .reference_quality import check_keys, read_raw
from .style_cap_sources import request


FIELDS = KEYS + [NATIVE['parent_profit'], NATIVE['parent_equity']]
DISCLOSURES = ['symbol', 'end_date', 'actual_disclosure_date', 'expected_disclosure_date']


def finance_root(settings):
    return settings.reports / 'forward_selection_v1'


def finance_requests(codes, signal):
    day = pd.Timestamp(signal)
    last = (day + pd.Timedelta(days=1)).to_period('Q') - 1
    first = last - 7
    quarters = [f'{q.year}q{q.quarter}' for q in (first, last)]
    codes = sorted(codes)
    if not codes or len(set(codes)) != len(codes):
        raise ValueError('empty_or_duplicate_finance_scope')
    tasks = [request(f'cap_{i}', group, day.date(), day.date())
             for i, group in enumerate(batched(codes, 800))]
    for i, group in enumerate(batched(codes, 160)):
        tasks.append(report_task(f'filings_{i}', group, *quarters, signal, fields=FIELDS))
        for half in (0, 1):
            subset = group[half::2]
            if subset:
                tasks.append(report_task(f'keys_{i}_{half}', subset, *quarters, signal, fields=KEYS))
        tasks.append(dict(id=f'dates_{i}', method='get_stock_disclosure_date', params=dict(
            symbol=list(group), start_date=str(first.start_time.date()), end_date=signal, fields=DISCLOSURES.copy())))
    return tasks


def finance_retries(reader, entries):
    """全源缺失或同一证券组的版本键不一致时，仅重收相关批次。"""
    failed = {r['task']['id'] for r in entries if r['status'] not in ('OK', 'EMPTY')}
    if failed:
        return failed
    groups = {}
    dates = []
    for row in entries:
        task = row['task']
        if task['method'] == 'get_stock_disclosure_date':
            dates.append(row)
        elif task['method'] == 'get_fina_reports':
            group = task['id'].split('_')[1]
            groups.setdefault(group, []).append(row)
    retries = set()
    if dates and not any(r['rows'] for r in dates):
        retries.update(r['task']['id'] for r in dates)
    if groups and not any(r['rows'] for rows in groups.values() for r in rows):
        return retries | {r['task']['id'] for rows in groups.values() for r in rows}
    for rows in groups.values():
        primary, witnesses = None, Counter()
        for row in rows:
            task = row['task']
            raw, _ = read_raw(reader, row['record'])
            counts = multiset(normalized(raw, task), KEYS)
            if task['params']['fields'] == FIELDS:
                primary = counts
            else:
                witnesses.update(counts)
        if primary != witnesses:
            retries.update(r['task']['id'] for r in rows)
    return retries


def collect_inputs(settings, session, reader):
    signal = session['signal']
    deadline = opening(session['decision'])
    day_root = finance_root(settings) / 'inputs' / signal
    with exclusive_file_lock(day_root / 'capture.lock'):
        done = day_root / 'capture.json'
        if done.exists():
            return file_reference(settings, done)
        if session['event']:
            event = reader.json(session['event'])
            record = reader.json(event['record'])
            snap_ref = record['input_snapshot']
            snap = reader.json(snap_ref)
            if (record['record_mode']!='prospective' or snap['signal_date']!=signal or
                    aware(record['planned_decision_at'])!=deadline or aware(event['committed_at_utc'])>=deadline):
                raise ValueError('invalid_momentum_input')
        else:
            deployment, plan, calendar = registered(settings,reader)
            days, planned = window(calendar,signal)
            if deadline!=planned or not close_available(signal)<=aware(actual_now())<deadline:
                raise ValueError('outside_live_input_window')
            staging = day_root/uuid4().hex
            staging.mkdir()
            frame, stats, receipts = receive_population(settings,reader,plan,days,deadline,refresh=True)
            snap = dict(signal_date=signal,deployment=deployment,calendar_dates=calendar.strftime('%Y-%m-%d').tolist(),
                        candidates=save_frame(settings,staging,'candidates',frame),**stats,**receipts)
            snap_ref = save_json(settings,staging,'population',snap)
        with duckdb.connect() as con:
            codes = con.read_parquet(str(reader.file(snap['candidates']))).project('stock_code').df().stock_code
        tasks = finance_requests(codes, signal)
        attempt = day_root / uuid4().hex
        attempt.mkdir(parents=True)
        started = actual_now().isoformat()
        # Resume validated requests from the first attempt's private catalog. Empty caps
        # have a separate, fresh crosscheck before the decision deadline.
        catalogs = sorted(day_root.glob('*/receipts.duckdb'), key=lambda p:p.stat().st_ctime_ns)
        request_settings = replace(settings, catalog=catalogs[0] if catalogs else attempt/'receipts.duckdb')
        previous = max(day_root.glob('*/failure.json'), key=lambda p:p.stat().st_mtime_ns, default=None)
        refresh = reader.json(file_reference(settings, previous)).get('failed_requests', []) if previous else []
        path = collect(request_settings, tasks, progress=lambda _: None, refresh_tasks=refresh)
        coll_ref = file_reference(settings, path)
        entries = reader.json(coll_ref)['results']
        record = dict(kind='forward_finance_receipts_v1', signal=signal, decision=session['decision'],
                      deadline=deadline.isoformat(), started_at=started, collection=coll_ref,
                      candidates=len(codes), candidate_keys_sha256=snap['candidate_keys_sha256'],
                      momentum_event=session['event'], momentum_snapshot=snap_ref,
                      completed_at=actual_now().isoformat())
        failures = sorted(finance_retries(reader, entries))
        if failures or len(entries) != len(tasks):
            json_new(attempt / 'failure.json', record | dict(failed_requests=failures))
            raise ValueError('financial_receipts_incomplete')
        json_new(done, record)
        return file_reference(settings, done)


def receive_due(settings):
    reader = PublicationReader(settings)
    now = aware(actual_now())
    receipts = []
    status = campaign_status(settings)
    by_signal = {s['signal']:s for s in status['sessions']}
    _,plan,calendar = registered(settings,reader)
    for p in (finance_root(settings)/'inputs').glob('????-??-??/capture.json'):
        previous=reader.json(file_reference(settings,p))
        by_signal.setdefault(previous['signal'],dict(signal=previous['signal'],decision=previous['decision'],
                                                      event=previous['momentum_event']))
    for signal,decision in zip(calendar[:-1],calendar[1:]):
        if not close_available(signal)<=now<opening(decision) or now<aware(plan['registered_at']):
            continue
        day=str(signal.date())
        by_signal.setdefault(day,dict(signal=day,decision=str(decision.date()),event=None))
    for day in by_signal.values():
        existing = finance_root(settings) / 'inputs' / day['signal'] / 'capture.json'
        if existing.exists() or close_available(day['signal'])<=now<opening(day['decision']):
            receipts.append(collect_inputs(settings, day, reader))
    return receipts


def crosscheck_requests(codes, calendar, day):
    i = calendar.index(day)
    codes = sorted(codes)
    tasks = [request(f'range_{k}', part, calendar[i-2], day) for k,part in enumerate(batched(codes,800))]
    tasks.append(request('repeat', codes[::max(1,len(codes)//12)][:12], calendar[i-3], day))
    return tasks


def price_crosscheck(settings, tasks, folder):
    """Use overlapping date ranges and an independent small batch; never carry yesterday's cap."""
    coll = collect(replace(settings,catalog=folder/'crosscheck.duckdb'), tasks, progress=lambda _:None)
    return file_reference(settings,coll)


def read_collection(reader, ref, expected=None):
    collection = reader.json(ref)
    items = collection['results']
    if expected is not None and [row['task'] for row in items] != expected:
        raise ValueError('financial_request_scope_changed')
    for row in items:
        if row['status'] not in ('OK','EMPTY'):
            raise ValueError('financial_source_request_failed')
        task = row['task']
        raw, meta = read_raw(reader,row['record'])
        if (meta['method']!=task['method'] or meta['params']!=task['params']
                or meta['batch_id']!=row['record']['batch_id'] or meta['fetched_at']!=row['fetched_at']):
            raise ValueError('financial_raw_receipt_mismatch')
        yield task, raw, row


def cap_frame(raw, task, row):
    columns = ['stock_code','cap_day','market_cap','cap_batch','cap_received_at']
    if raw.empty:
        return pd.DataFrame(columns=columns)
    df = raw.rename(columns={'symbol':'stock_code'}).copy()
    df['cap_day'] = pd.to_datetime(df.date,format='%Y%m%d',errors='raise')
    df['market_cap'] = pd.to_numeric(df.market_cap,errors='raise')
    df['cap_batch'] = row['record']['batch_id']
    df['cap_received_at'] = aware(row['fetched_at'])
    p=task['params']
    if not df.stock_code.isin(p['symbol']).all() or not df.cap_day.between(p['start_date'],p['end_date']).all():
        raise ValueError('cap_outside_request')
    check_keys(df,['stock_code','cap_day'])
    return df[columns]
