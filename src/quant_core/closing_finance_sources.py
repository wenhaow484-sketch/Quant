"""Read pinned closing evidence and use the registered, metered SDK for increments."""
from datetime import date
from itertools import batched
from collections import defaultdict
import re

import numpy as np
import pandas as pd

from .financial_collection import normalized, report_task
from .forward_finance_inputs import DISCLOSURES, FIELDS, KEYS, cap_frame
from .infra.artifacts import file_reference
from .reference_data import collect
from .reference_quality import read_raw
from .style_cap_sources import request


def fetch(settings, reader, tasks, *, refresh=False):
    if not tasks:
        return None, []
    path = collect(settings, tasks, progress=lambda _: None,
                   refresh_tasks=[t['id'] for t in tasks] if refresh else [])
    ref = file_reference(settings, path)
    rows = reader.json(ref)['results']
    if [r['task'] for r in rows] != tasks:
        raise ValueError('closing_finance_request_plan_mismatch')
    return ref, rows


def checked_raw(reader, row):
    raw, meta = read_raw(reader, row['record'])
    if (meta['method'] != row['task']['method'] or meta['params'] != row['task']['params']
            or meta['fetched_at'] != row['fetched_at'] or meta['batch_id'] != row['record']['batch_id']):
        raise ValueError('closing_finance_invalid_raw_receipt')
    return raw


def changed_codes(previous, witness, fields):
    a = previous.groupby(fields, dropna=False).size()
    b = witness.groupby(fields, dropna=False).size()
    diff = a.sub(b, fill_value=0)
    return set(diff.index.get_level_values('symbol')[diff.ne(0)])


def amount_conflicts(previous, current):
    """An otherwise identical edition changed amounts without a new dated version key."""
    old_keys = pd.MultiIndex.from_frame(previous[KEYS].drop_duplicates())
    new_keys = pd.MultiIndex.from_frame(current[KEYS].drop_duplicates())
    shared = old_keys.intersection(new_keys)
    result = current.copy()
    current_index = pd.MultiIndex.from_frame(result[KEYS])
    for field, flag in zip(FIELDS[-2:], ('unverified_profit','unverified_equity')):
        old = previous.groupby(KEYS+[field],dropna=False).size()
        new = result.groupby(KEYS+[field],dropna=False).size()
        difference = old.sub(new,fill_value=0)
        conflicts = difference[difference.ne(0)].index.droplevel(-1).intersection(shared)
        if flag in previous:
            marked = previous.loc[previous[flag].eq(True),KEYS]
            conflicts = conflicts.union(pd.MultiIndex.from_frame(marked))
        result[flag] = current_index.isin(conflicts)
    return result


def update_filings(settings, reader, day, codes, previous, disclosures):
    # Both the version keys and actual disclosure dates are checked even when no amounts changed.
    quarter = (pd.Timestamp(day) + pd.Timedelta(days=1)).to_period('Q') - 1
    first = quarter - 7
    bounds = [str(p).lower() for p in (first, quarter)]
    tasks = []
    for i, group in enumerate(batched(sorted(codes), 160)):
        # No provider edition digest is available. Include both amounts in the daily
        # version index so a silent rewrite of an existing edition is detectable.
        tasks.append(report_task(f'versions_{i}', group, *bounds, day, fields=FIELDS))
        tasks.append(dict(id=f'dates_{i}', method='get_stock_disclosure_date', params=dict(
            symbol=list(group), start_date=str(first.start_time.date()), end_date=day,
            fields=DISCLOSURES.copy())))
    evidence, rows = fetch(settings, reader, tasks, refresh=True)
    witnesses, dates, failed = [], [], {}
    for row in rows:
        task = row['task']
        batch = task['params']['symbol']
        if row['status'] not in ('OK','EMPTY'):
            failed.update(dict.fromkeys(batch, task['method'] + '_' + row.get('category','failed')))
            continue
        raw = checked_raw(reader, row)
        if task['method'] == 'get_fina_reports':
            witnesses.append(normalized(raw, task))
        else:
            if not raw.empty and (not set(DISCLOSURES) <= set(raw)
                                  or not raw.symbol.isin(task['params']['symbol']).all()):
                raise ValueError('closing_disclosure_scope')
            dates.append(raw.reindex(columns=DISCLOSURES).assign(
                batch_id=row['record']['batch_id'], received_at=pd.Timestamp(row['fetched_at'])))
    witness = pd.concat(witnesses, ignore_index=True) if witnesses else pd.DataFrame(columns=FIELDS)
    dates = pd.concat(dates, ignore_index=True) if dates else pd.DataFrame(columns=DISCLOSURES)
    old = previous.loc[previous.symbol.isin(codes) & previous.quarter.between(*bounds)]
    visible_old = old.loc[old.date.astype(str).le(day.replace('-', ''))]
    counts = visible_old.groupby(KEYS).size().sub(witness.groupby(KEYS).size(),fill_value=0)
    vanished = set(counts.index.get_level_values('symbol')[counts.gt(0)])
    public_days = ['symbol','end_date','actual_disclosure_date']
    def known_public(frame):
        return frame.loc[frame.symbol.isin(codes) & frame.actual_disclosure_date.notna()
                         & frame.actual_disclosure_date.astype(str).le(day.replace('-',''))
                         & frame.end_date.astype(str).ge(first.start_time.strftime('%Y%m%d')),public_days]
    previous_public = pd.MultiIndex.from_frame(known_public(disclosures).drop_duplicates())
    now_public = pd.MultiIndex.from_frame(known_public(dates).drop_duplicates())
    for s in previous_public.difference(now_public).get_level_values('symbol').unique():
        failed.setdefault(s, 'previously_observed_disclosure_date_changed_or_absent')
    changed = changed_codes(visible_old, witness, FIELDS) - failed.keys()
    # Preserve old raw archives. Changes including removals get a second, complete projection.
    tasks = [report_task(f'amounts_{i}', group, *bounds, day, fields=FIELDS)
             for i, group in enumerate(batched(sorted(changed), 120))]
    amount_ref, amounts = fetch(settings, reader, tasks, refresh=True)
    pieces = []
    for row in amounts:
        task = row['task']
        if row['status'] not in ('OK','EMPTY'):
            failed.update(dict.fromkeys(task['params']['symbol'], 'report_amounts_' + row.get('category','failed')))
            continue
        f = normalized(checked_raw(reader, row), task)
        ref = witness.loc[witness.symbol.isin(task['params']['symbol'])]
        disagreement = changed_codes(f, ref, FIELDS)
        failed.update(dict.fromkeys(disagreement, 'reported_version_keys_or_amounts_disagree'))
        for s in vanished.intersection(task['params']['symbol']) - disagreement:
            failed[s] = 'previously_observed_version_withdrawn_on_recheck'
        f = f.loc[~f.symbol.isin(failed)]
        f = amount_conflicts(visible_old.loc[visible_old.symbol.isin(f.symbol)], f)
        pieces.append(f.assign(batch_id=row['record']['batch_id'], received_at=pd.Timestamp(row['fetched_at'])))
    accepted = set(codes) - failed.keys()
    pieces.append(visible_old.loc[visible_old.symbol.isin(accepted - changed)])
    return (pd.concat([previous.loc[~previous.symbol.isin(accepted)], *pieces], ignore_index=True),
            pd.concat([disclosures.loc[~disclosures.symbol.isin(accepted)],
                       dates.loc[dates.symbol.isin(accepted)]], ignore_index=True),
            [r for r in (evidence, amount_ref) if r], len(changed), failed)


CAP_FIELDS = ['stock_code', 'cap_day', 'market_cap', 'cap_batch', 'cap_received_at']


def reduce_caps(observations):
    if not observations:
        return pd.DataFrame(columns=CAP_FIELDS + ['market_cap_reason'])
    all_rows = pd.concat(observations, ignore_index=True)
    cols = ['stock_code', 'cap_day']
    # Repeat observations agree to the same tolerance used in the prospective review.
    stats = all_rows.groupby(cols).market_cap.agg(['min', 'max', 'size', 'count'])
    conflict = (~np.isclose(stats['min'], stats['max'], rtol=1e-10, atol=0, equal_nan=True)
                | (stats['size'].ne(stats['count']) & stats['count'].gt(0)))
    first = all_rows.sort_values('cap_received_at').drop_duplicates(cols).set_index(cols)
    first['market_cap_reason'] = np.where(conflict.reindex(first.index), 'conflict', np.where(
        np.isfinite(first.market_cap) & first.market_cap.gt(0), 'ok', 'invalid'))
    first['market_cap'] = first.market_cap.where(first.market_cap_reason.eq('ok'))
    return first.reset_index()


def get_caps(settings, reader, pools, review_paths, own_caps):
    start, end = min(pools), max(pools)
    observations, sources = [], []
    requests_by_key = defaultdict(set)
    populations = {day:set(codes) for day,codes in pools.items()}
    def add(ref, use_ids=None):
        if ref in sources:
            return
        relevant = []
        for row in reader.json(ref)['results']:
            t = row['task']
            p = t['params']
            if (t['method'] == 'get_factor' and 'market_cap' in p['factors']
                    and p['start_date'] <= end and p['end_date'] >= start
                    and (use_ids is None or t['id'] in use_ids)):
                if row['status'] in ('OK', 'EMPTY'):
                    relevant.append(row)
        if relevant:
            sources.append(ref)
        for row in relevant:
            t = row['task']
            if re.fullmatch(r'cap_\d+_\d+',t['id']):
                received = pd.Timestamp(row['fetched_at']).tz_convert('Asia/Shanghai').date().isoformat()
                params = t['params']
                for day, population in populations.items():
                    if params['start_date'] <= day <= params['end_date'] and day < received:
                        for code in population.intersection(params['symbol']):
                            requests_by_key[(day,code)].add(received)
            f = cap_frame(checked_raw(reader, row), row['task'], row)
            if not f.empty:
                observations.append(f.loc[f.cap_day.between(start, end)])

    for p in review_paths:
        review = reader.json(file_reference(settings, p))
        add(review['cap_crosscheck'])
        add(reader.json(review['input_receipt'])['collection'])
    for ref in own_caps:
        add(ref)
    old = reduce_caps(observations)
    seen = {(str(pd.Timestamp(d).date()), c) for c, d in old[['stock_code','cap_day']].itertuples(index=False)}
    def confirmed_absent(frame):
        # The market feed must actually contain this day. Two distinct later
        # reception dates avoid treating one delayed batch or a same-run sample as proof.
        published = set(pd.to_datetime(frame.loc[frame.market_cap_reason.eq('ok'),'cap_day']).dt.strftime('%Y-%m-%d'))
        return {key for key,dates in requests_by_key.items() if key[0] in published and len(dates)>=2}
    seen.update(confirmed_absent(old))
    tasks = []
    for n, group in enumerate(batched(sorted(pools), 5)):
        missing = sorted({c for day in group for c in pools[day] if (day,c) not in seen})
        if not missing:
            continue
        for i, part in enumerate(batched(missing, 350)):
            tasks.append(request(f'cap_{n}_{i}', part, group[0], group[-1]))
        sample = missing[::max(1,len(missing)//16)][:16]
        # Different range even for a one-code pool.
        before = (date.fromisoformat(group[0]) - pd.Timedelta(days=3)).isoformat()
        tasks.append(request(f'cap_check_{n}', sample, before, group[-1]))
    ref, receipts = fetch(settings, reader, tasks, refresh=True)
    if ref:
        add(ref)
        if ref not in sources:
            sources.append(ref)
    errors = {day:set() for day in pools}
    for row in receipts:
        if row['status'] not in ('OK','EMPTY'):
            p = row['task']['params']
            for day in errors:
                if p['start_date'] <= day <= p['end_date']:
                    errors[day].update(set(p['symbol']).intersection(pools[day]))
    values = reduce_caps(observations)
    recorded = {(str(pd.Timestamp(d).date()), c) for c,d in values[['stock_code','cap_day']].itertuples(index=False)}
    absent = confirmed_absent(values) - recorded
    if absent:
        rows = pd.DataFrame([(code,pd.Timestamp(day)) for day,code in sorted(absent)],columns=['stock_code','cap_day'])
        rows['market_cap_reason'] = 'absent_after_two_later_checks'
        values = pd.concat([values,rows],ignore_index=True)
    return values, sources, errors
