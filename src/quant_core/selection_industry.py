"""Reconstruct retrospective holdings classifications from dated, cross-checked vendor receipts."""
import json
from dataclasses import replace

import duckdb
import pandas as pd

from .config import PROJECT_ROOT
from .market_month import file_reference, immutable_report
from .published_experiments import PublicationReader
from .reference_data import ReferenceProvider, collect
from .reference_quality import read_raw
from .selection_exposure import sector_snapshot


def selection_accounts(reader):
    pin = json.loads((PROJECT_ROOT / 'config/selection_release_v1.json').read_bytes())['historical']
    historical = reader.json(pin)
    return pin, {name: reader.json(ref)['results'][0] for name, ref in historical['sources'].items()}


def dated_scope(reader, accounts):
    frames = []
    with duckdb.connect() as con:
        for account in accounts.values():
            outputs = account['account']['outputs']
            for key, sql in (
                ('holdings', 'SELECT DISTINCT date,stock_code FROM read_parquet(?)'),
                ('orders', """SELECT DISTINCT signal_date AS date,stock_code FROM read_parquet(?)
                              WHERE status='simulated' AND side='buy'"""),
            ):
                frames.append(con.execute(sql, [str(reader.file(outputs[key]))]).df())
    return pd.concat(frames, ignore_index=True).drop_duplicates().sort_values(['date', 'stock_code'])


def tasks_for_day(day, codes):
    date = str(pd.Timestamp(day).date())
    base = {'reference': 'sws_2021', 'date': date}
    tasks = [dict(id=date+'_catalog', method='get_industry_detail', params=base | {'level':'L1', 'fields':[]})]
    codes = sorted(set(codes))
    for start in range(0, len(codes), 250):
        subset = base | {'stock_symbol': codes[start:start+250]}
        tasks += [
            dict(id=f'{date}_interval_{start}', method='get_industry_constituents', params=subset | {'fields':[]}),
            dict(id=f'{date}_point_{start}', method='get_stock_industry', params=subset | {'level':'L1'}),
        ]
    return tasks


def confirmed_intervals(reader, receipt):
    frames = {'interval': [], 'point': [], 'catalog': []}
    codes, days = set(), set()
    for result in reader.json(receipt)['results']:
        if result['status'] not in ('OK', 'EMPTY'):
            raise ValueError('industry_receipt_incomplete: ' + str(result.get('category')))
        day, category, *_ = result['task']['id'].split('_')
        days.add(day)
        codes.update(result['task']['params'].get('stock_symbol', []))
        frame, _ = read_raw(reader, result['record'])
        frames[category].append(frame)
    if len(days) != 1:
        raise ValueError('each_industry_receipt_requires_one_date')
    day = days.pop()
    intervals, points, catalog = (pd.concat(frames[k], ignore_index=True) for k in ('interval', 'point', 'catalog'))
    sectors = sector_snapshot(codes, day, intervals, points, catalog).dropna(subset=['sector'])
    if sectors.empty:
        return pd.DataFrame(columns=['stock_code', 'from_date', 'until_date', 'sector', 'anchor'])
    intervals = intervals.assign(from_date=pd.to_datetime(intervals.in_date, format='%Y%m%d'),
                                until_date=pd.to_datetime(intervals.out_date, format='%Y%m%d'))
    anchor = pd.Timestamp(day)
    active = intervals.loc[intervals.from_date.le(anchor) & (intervals.until_date.gt(anchor) | intervals.until_date.isna())]
    active = active.loc[active.stock_symbol.isin(sectors.stock_symbol)]
    confirmed = sectors.merge(active, on='stock_symbol', validate='one_to_one').rename(columns={'stock_symbol':'stock_code'})
    return confirmed.assign(anchor=anchor)[['stock_code', 'from_date', 'until_date', 'sector', 'anchor']]


def retrospective_map(scope, intervals):
    # An open interval is certified only up to its dated lookup. Never carry it forward.
    if scope.duplicated(['stock_code','date']).any():
        raise ValueError('duplicate_industry_scope')
    pairs = scope.merge(intervals, on='stock_code')
    valid = pairs.date.ge(pairs.from_date) & pairs.date.le(pairs.anchor)
    valid &= pairs.until_date.isna() | pairs.date.lt(pairs.until_date)
    matches = pairs.loc[valid, ['stock_code','date','sector']].drop_duplicates()
    matches = matches.loc[~matches.duplicated(['stock_code','date'], keep=False)]
    return scope.merge(matches, how='left', on=['stock_code','date'], validate='one_to_one')


def collect_industry(settings):
    reader = PublicationReader(settings)
    pin, accounts = selection_accounts(reader)
    scope = dated_scope(reader, accounts)
    # This collector owns only its catalog and writer lock. The provider uses the
    # unmodified warehouse settings for the shared account-wide network ledger.
    state = settings.state / 'selection_style_industry_v1'
    collector = replace(settings, state=state, catalog=state/'receipts.duckdb')
    receipts = []
    # Start at the last observed session and fetch earlier as-ofs for unresolved names only.
    # Each anchor is checked against both membership APIs and the dated L1 catalog.
    intervals = pd.DataFrame(columns=['stock_code','from_date','until_date','sector','anchor'])
    for month, rows in reversed(list(scope.groupby(scope.date.dt.to_period('M')))):
        unresolved = rows if intervals.empty else retrospective_map(rows, intervals).query('sector.isnull()',engine='python')
        if unresolved.empty:
            continue
        day = rows.date.max()
        tasks = tasks_for_day(day, unresolved.stock_code)
        receipt = file_reference(settings, collect(collector, tasks, provider=ReferenceProvider(settings, tasks)))
        added = confirmed_intervals(reader, receipt)
        receipts.append(receipt)
        if not added.empty:
            intervals = pd.concat([intervals, added], ignore_index=True) if not intervals.empty else added
        print('Verified industry anchor', str(month), 'requested', unresolved.stock_code.nunique(),
              'classified', len(added), flush=True)
    manifest = dict(kind='selection_style_industry_v1', historical=pin, receipts=receipts,
                    source_available_at_verified=False, classification='sws_2021_L1')
    return file_reference(settings, immutable_report(settings,'selection_style_industry',manifest))


def historical_sector_feature(manifest, rows, cutoff):
    """Fail closed unless every candidate has independent, pre-decision publication evidence."""
    if manifest.get('source_available_at_verified') is not True or 'available_at' not in rows:
        raise ValueError('historical_industry_publication_time_unverified')
    if rows.sector.isna().any() or pd.to_datetime(rows.available_at, utc=True).isna().any():
        raise ValueError('incomplete_industry_evidence')
    if not pd.to_datetime(rows.available_at, utc=True).lt(pd.to_datetime(cutoff, utc=True)).all():
        raise ValueError('industry_not_available_before_decision')
    return rows.sector.copy()
