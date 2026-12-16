"""Versioned daily market and financial observations after the last closed month."""
import json
from collections import deque
from datetime import date, time, timedelta
from itertools import groupby
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from .infra.hashing import sha256
from .infra.artifacts import utc_now
from .locking import exclusive_file_lock
from .market_cache import read_evidence, evidence_id
from .market_factor_store import current_market
from .infra.parquet import save_partition
from .infra.publication import update_pointer, write_object
from .infra.publication import PublicationReader
from .research_cache import calendar_from_cache


KIND = 'closing_update_v1'
PRICE = ['open', 'high', 'low', 'close']
QUANTITY = ['volume_shares', 'amount_cny']
TRACKED = [*PRICE, *QUANTITY, 'pre_close', 'open_post', 'close_post', 'limit_up', 'limit_down',
           'trade_status_native', 'is_st', 'is_suspended', 'market_cap_cny', 'ep', 'bp']


def latest(settings):
    pointer = settings.reports / KIND / 'current.json'
    if not pointer.is_file():
        return None
    reference = json.loads(pointer.read_bytes())
    result = PublicationReader(settings).json(reference)
    if result['kind'] != KIND or result['dates'] != sorted(result['days']):
        raise ValueError('closing_release_invalid')
    return result | {'release': reference}


def load_day(settings, day, release=None):
    release = latest(settings) if release is None else release
    entry = release['days'][day]
    path = PublicationReader(settings).file(entry['data'])
    with duckdb.connect() as con:
        return con.execute('SELECT * FROM read_parquet(?, hive_partitioning=false) ORDER BY stock_code',
                           [str(path)]).df()


def closed_through(now):
    local = pd.Timestamp(now).tz_convert('Asia/Shanghai')
    return local.date() if local.time() >= time(15, 1) else local.date() - timedelta(days=1)


def _calendar(settings, seed, year, write):
    params = dict(start_date=f'{year}0101', end_date=f'{year}1231', exchange='SH')
    pointer = settings.reports / KIND / 'calendars' / f'{year}.json'
    if seed['params']['start_date'] <= params['start_date'] and seed['params']['end_date'] >= params['end_date']:
        ref = seed
    elif pointer.exists():
        ref = json.loads(pointer.read_bytes())
    else:
        if not write:
            raise ValueError(f'closing_calendar_not_received_{year}')
        from .forward_inputs import ReceiptSource
        with ReceiptSource(settings) as source:
            record, = source.fetch([('get_trade_cal', params)])
        ref = dict(kind='lake', record=record, method='get_trade_cal', params=params)
    if (ref['method'] != 'get_trade_cal' or ref['params'].get('exchange') != 'SH'
            or ref['params']['start_date'] > params['start_date'] or ref['params']['end_date'] < params['end_date']):
        raise ValueError('closing_calendar_scope_invalid')
    # Check the entire annual response, including closed days, before trusting it for scheduling.
    raw, meta = read_evidence(settings, ref)
    days = calendar_from_cache([(raw, meta | {'evidence_id': evidence_id(ref)})],
                               required_range=(params['start_date'], params['end_date']))
    if write and ref is not seed and not pointer.exists():
        pointer.parent.mkdir(parents=True, exist_ok=True)
        update_pointer(pointer, ref)
    return days, ref


def plan(settings, *, through=None, now=None, write_calendar=False):
    last_close = closed_through(now if now is not None else pd.Timestamp.now(tz='UTC'))
    end = date.fromisoformat(through) if through else last_close
    if end > last_close:
        raise ValueError('closing_day_has_not_closed')
    baseline_ref, baseline = current_market(settings)
    if baseline is None:
        raise ValueError('closing_baseline_release_missing')
    old = latest(settings)
    last_month = max(baseline['months'])
    start = (date.fromisoformat(old['tracking_from']) if old else
             (pd.Period(last_month, freq='M') + 1).start_time.date())
    seed_core = baseline['months'][last_month]['source']['base_core']
    seed = PublicationReader(settings).json(seed_core['quality'])['calendar_source']['reference']
    dates, calendars = [], {}
    for year in range(start.year, end.year + 1):
        days, calendars[str(year)] = _calendar(settings, seed, year, write_calendar)
        dates.extend(d.date().isoformat() for d in days if start <= d.date() <= end)
    previous = (old or {}).get('days', {})
    new = [d for d in dates if d not in previous]
    pending = [d for d in dates if d in previous and previous[d]['summary']['retry_pending']]
    return dict(tracking_from=start.isoformat(), through=end.isoformat(), dates=dates,
                new=new, pending=pending, calendars=calendars, baseline=baseline_ref)


def _join(day, quotes, finance):
    def validated(frame):
        if (frame.empty or frame.stock_code.isna().any() or frame.stock_code.duplicated().any()
                or not pd.to_datetime(frame.trade_date).eq(pd.Timestamp(day)).all()):
            raise ValueError('closing_security_days_invalid')
        return frame.assign(trade_date=pd.Timestamp(day))
    quotes, finance = validated(quotes), validated(finance)
    if set(quotes.stock_code) != set(finance.stock_code):
        raise ValueError('closing_finance_universe_mismatch')
    keys = ['stock_code', 'trade_date']
    if (set(quotes.columns) & set(finance.columns)) - set(keys):
        raise ValueError('closing_overlapping_source_columns')
    frame = quotes.merge(finance, on=keys, validate='one_to_one').sort_values('stock_code').reset_index(drop=True)
    for col in [*PRICE, *QUANTITY, 'open_post', 'close_post', 'market_cap_cny', 'ep', 'bp']:
        values = frame[col].dropna()
        if not np.isfinite(values.astype(float)).all():
            raise ValueError('closing_nonfinite_values')
    if (frame[PRICE + ['open_post', 'close_post', 'market_cap_cny']].le(0).any().any()
            or frame[QUANTITY].lt(0).any().any()):
        raise ValueError('closing_invalid_price_size')
    return frame


def _summary(day, frame, quotes, finance):
    return dict(trade_date=day, securities=len(frame), price_complete=int(frame[PRICE].notna().all(axis=1).sum()),
                volume_amount_complete=int(frame[QUANTITY].notna().all(axis=1).sum()),
                cap_complete=int(frame.market_cap_cny.notna().sum()), finance_checked=int(frame.finance_checked.eq(True).sum()),
                ep_complete=int(frame.ep.notna().sum()), bp_complete=int(frame.bp.notna().sum()),
                missing_counts={col: int(frame[col].isna().sum()) for col in TRACKED},
                retry_pending=bool(quotes.get('retry_pending') or finance.get('retry_pending')))


def _producer():
    return {name: sha256(Path(__file__).with_name(name + '.py'))
            for name in ('closing_update', 'closing_quotes', 'closing_finance', 'closing_finance_sources',
                         'forward_finance_quality')}


def _publish(settings, old, new_entries, task, implementation):
    folder = settings.reports / KIND
    days = (old or {}).get('days', {}) | new_entries
    ordered = sorted(days)
    value = dict(kind=KIND, tracking_from=task['tracking_from'], as_of=ordered[-1], published_at=utc_now(),
                 research_ready=False, baseline=task['baseline'], dates=ordered, days=days,
                 summary=[days[d]['summary'] for d in ordered], implementation=implementation)
    ref = write_object(settings, folder/'releases', value)
    update_pointer(folder/'current.json', ref)
    return value | {'release': ref}


def _run_group(settings, days, task, implementation, old, quotes_fn, finance_fn):
    # Financial retries use the exact same stock universe and price receipts already published.
    quotes = {}
    reader = PublicationReader(settings)
    for d in days:
        entry = (old or {}).get('days', {}).get(d)
        if entry:
            evidence = reader.json(entry['source'])
            if ('quote_columns' in evidence and not evidence['quotes'].get('retry_pending') and
                    evidence['implementation'].get('closing_quotes') == implementation.get('closing_quotes')):
                quotes[d] = (load_day(settings, d, old)[evidence['quote_columns']], evidence['quotes'])
    for _, missing in _session_groups(set(days) - quotes.keys(), days):
        quotes.update(quotes_fn(settings, missing))
    if set(quotes) != set(days):
        raise ValueError('closing_quote_dates_incomplete')
    finance = finance_fn(settings, {d: quotes[d][0].stock_code.tolist() for d in days})
    if set(finance) != set(days):
        raise ValueError('closing_finance_dates_incomplete')
    entries = {}
    for d in days:
        bars, quote_meta = quotes[d]
        values, finance_meta = finance[d]
        frame = _join(d, bars, values)
        evidence = dict(trade_date=d, quotes=quote_meta, quote_columns=bars.columns.tolist(),
                        finance=finance_meta, implementation=implementation,
                        calendar=task['calendars'][d[:4]])
        source = write_object(settings, settings.reports/KIND/'sources', evidence)
        partition = settings.mart/KIND/d/(source['sha256']+'.parquet')
        data = save_partition(settings, frame, partition)
        entries[d] = dict(data=data, source=source, summary=_summary(d, frame, quote_meta, finance_meta))
    if old and all(old['days'].get(d) == record for d, record in entries.items()):
        return old
    return _publish(settings, old, entries, task, implementation)


def _session_groups(selected, calendar):
    """State/range sources require a run of consecutive sessions within one month."""
    selected = set(selected)
    for key, group in groupby(calendar, key=lambda day: (day in selected, day[:7])):
        included, month = key
        if included:
            yield month, list(group)


def run(settings, *, through=None, retry_day=None, recheck_from=None, notify=None):
    from .closing_quotes import collect_quotes_range
    from .closing_finance import collect_finance_range
    folder = settings.reports / KIND
    with exclusive_file_lock(folder/'update.lock', timeout=5):
        task = plan(settings, through=through, write_calendar=True)
        if retry_day is not None and retry_day not in task['dates']:
            raise ValueError('closing_retry_day_out_of_calendar')
        if recheck_from is not None and (retry_day or recheck_from not in task['dates']):
            raise ValueError('closing_recheck_range_invalid')
        old = latest(settings)
        # Process missing sessions first. Recheck outstanding supplier gaps in a separate pass.
        retries = task['pending']
        if recheck_from:
            retries = [d for d in task['dates'] if d >= recheck_from]
        elif retry_day:
            retries = [retry_day]
        groups = [task['new'], sorted(set(retries) - set(task['new']))]
        implementation = _producer()
        queue = deque(days for group in groups for _, days in _session_groups(group, task['dates']))
        incomplete = []
        while queue:
            days = queue.popleft()
            if notify:
                notify(dict(stage='collect', first=days[0], last=days[-1], sessions=len(days)))
            try:
                old = _run_group(settings, days, task, implementation, old, collect_quotes_range, collect_finance_range)
            except ValueError as exc:
                if not str(exc).startswith(('closing_quote_source_incomplete:', 'missing_session_')):
                    raise
                if len(days) > 1:
                    # Only split a failed price range. Successful days can then be released independently.
                    queue.extendleft([d] for d in reversed(days))
                else:
                    incomplete.append(days[0])
            else:
                if notify:
                    notify(dict(stage='published', as_of=old['as_of'], sessions=len(days)))
        if incomplete:
            raise ValueError('closing_quotes_pending:' + ','.join(incomplete))
        return old
