"""Daily retrospective finance checks. Original prospective receipts keep their own clocks."""
from datetime import date
from itertools import groupby
import json
from uuid import uuid4

import duckdb
import numpy as np
import pandas as pd
from .infra.parquet import read_pinned_parquet

from .closing_finance_sources import get_caps, update_filings
from .config import PROJECT_ROOT
from .forward_finance_inputs import DISCLOSURES, FIELDS, finance_root
from .forward_finance_quality import dated_values
from .lab_data import save_frame, save_json
from .infra.artifacts import file_reference
from .prediction_archive import actual_now
from .infra.publication import PublicationReader
from .reference_quality import check_keys
from .target_recovery_panel import load_month


def _quarter(day):
    return (pd.Timestamp(day) + pd.Timedelta(days=1)).to_period('Q') - 1


def _reviews(settings):
    root = finance_root(settings) / 'reviews'
    return [max(paths) for folder in sorted(root.glob('????-??-??'))
            if (paths := list(folder.glob('*/result.json')))]


def _frame(reader, ref, columns=None):
    return read_pinned_parquet(reader.file(ref), columns=columns)


def _load_ledger(reader, paths, cached, end):
    choices = [(p.parent.parent.name, False, p) for p in paths]
    choices.extend((p.parent.parent.name, True, p) for p in cached)
    choices = [entry for entry in choices if _quarter(entry[0]) == _quarter(end)]
    if not choices:
        return (None, set(), pd.DataFrame(columns=FIELDS + ['batch_id','received_at']),
                pd.DataFrame(columns=DISCLOSURES + ['batch_id','received_at']), None)
    # A later snapshot of the same report window may supply a historical replay.
    # dated_values then excludes all disclosures/versions published on or after the signal day.
    day, ours, path = max(choices, key=lambda entry:(entry[0], entry[1], entry[2].stat().st_mtime_ns))
    ref = file_reference(reader.settings, path)
    result = reader.json(ref)
    if ours:
        if result['through'] != day:
            raise ValueError('closing_finance_snapshot_date')
        universe = set(result['codes'])
    else:
        if result['signal'] != day:
            raise ValueError('closing_finance_review_date')
        universe = set(_frame(reader, result['candidate_rows'], ['stock_code']).stock_code)
    return (day, universe, _frame(reader, result['versions']),
            _frame(reader, result['disclosure_dates']), ref)


def _book_sources(settings, reader, first_day):
    spec = json.loads((PROJECT_ROOT / 'config/target_recovery_release_v1.json').read_bytes())
    parts = reader.json(reader.json(spec['panel'])['outputs']['months'])
    # Never use a later worksheet to admit a contemporaneously disputed equity amount.
    before = [m for m in parts if m < first_day[:7]]
    if not before:
        raise ValueError('closing_finance_needs_prior_anchor')
    month = max(before)
    amounts = load_month(settings, month, view='financial_inputs')
    anchor = amounts.loc[amounts.trade_date.eq(amounts.trade_date.max())]
    source = json.loads((PROJECT_ROOT / 'config/style_cap_release_v2.json').read_bytes())['sources']
    statements = reader.json(source)['outputs']['statements']
    with duckdb.connect() as con:
        books = con.execute("""SELECT symbol AS issuer,lower(strftime(period,'%Y')||'q'||quarter(period)) AS quarter,
                disclosed AS csmar_disclosed, parent::DOUBLE AS csmar_parent,
                CASE WHEN ordinary_proof IS NOT NULL THEN parent
                     WHEN instruments>=0 AND coalesce(preferred,0)<=instruments+.01
                     AND abs(parent-instruments-displayed_ordinary)<=.01 THEN parent-instruments
                END::DOUBLE AS csmar_book FROM read_parquet(?)
                WHERE a_clean AND choices=1 AND disclosed IS NOT NULL""", [str(reader.file(statements))]).df()
    check_keys(books, ['issuer','quarter'])
    return anchor, books, dict(anchor_panel=spec['panel'], anchor_month=parts[month], statements=statements)


def _identity_history(reader, reviews, anchor):
    history = {str(anchor.trade_date.max().date()):anchor[['stock_code','security_id']]}
    for p in reviews:
        review = reader.json(file_reference(reader.settings, p))
        history[review['signal']] = _frame(reader, review['candidate_rows'], ['stock_code','security_id'])
    return history


def _verified_ids(history, day):
    # Use the registered identity and subsequent checked populations through the
    # signal day only. A reused code with multiple IDs needs dated identity evidence.
    frames = [f for d,f in sorted(history.items()) if d <= day]
    if not frames:
        return pd.Series(dtype=str, name='security_id')
    ids = pd.concat(frames).drop_duplicates()
    return ids.loc[~ids.stock_code.duplicated(keep=False)].set_index('stock_code').security_id


def daily_finance(day, codes, ids, reports, disclosures, anchor, books, caps, checked_at, failed=None):
    population = pd.DataFrame({'stock_code': sorted(codes)})
    population['security_id'] = population.stock_code.map(ids)
    proven = population.security_id.fillna('').str.extract(r'@(\d{8})$')[0]
    future_id = pd.to_datetime(proven, format='%Y%m%d').gt(day)
    population.loc[future_id, 'security_id'] = None
    f = dated_values(population, reports, disclosures, anchor, day,
                     books.loc[books.csmar_disclosed.lt(pd.Timestamp(day))], confirm_ep_annual_date=True)
    visible = reports.loc[reports.date.astype(str).lt(day.replace('-',''))]
    markers = visible.groupby(['symbol','quarter']).if_adjusted.agg(['min','max'])
    def flag(quarter, column):
        return pd.MultiIndex.from_arrays([f.stock_code,quarter]).isin(markers.index[markers[column].eq(1)])
    annual = f.quarter.astype('string').str.endswith('q4',na=False)
    f['report_adjustment_observed'] = flag(f.quarter, 'max')
    adjusted_only = flag(f.quarter,'min') | (~annual & (flag(f.annual_q,'min') | flag(f.prior_q,'min')))
    # One vendor-marked revision without an original edition cannot by itself prove
    # unchanged earnings. An already verified, matching earnings worksheet can.
    periods = pd.PeriodIndex(f.quarter.astype('string').str.upper(),freq='Q').end_time.normalize()
    ep_day = f.official_day.fillna(f.ep_annual_csmar_date.where(annual))
    anchored = (f.anchor_period.eq(periods) & f.first_disclosure.eq(ep_day)
                & f.version.lt(f.anchor_day)
                & (annual | (f.annual_version.lt(f.anchor_day) & f.prior_version.lt(f.anchor_day)))
                & np.isclose(f.parent_ttm,f.parent_profit_ttm_cny,rtol=1e-10,atol=.035))
    uncertain = adjusted_only & ~anchored & f.parent_ttm.notna()
    f.loc[uncertain,'parent_ttm'] = np.nan
    f.loc[uncertain,'ep_state'] = 'component_missing_or_revised'
    latest = visible.loc[visible.date.eq(visible.groupby(['symbol','quarter']).date.transform('max'))]
    def unresolved(field, quarter):
        if field not in latest:
            return pd.Series(False,index=f.index)
        records = latest.loc[latest[field].eq(True), ['symbol','quarter']]
        return pd.MultiIndex.from_arrays([f.stock_code,quarter]).isin(pd.MultiIndex.from_frame(records))
    ep_conflict = (unresolved('unverified_profit',f.quarter) | (~annual &
                   (unresolved('unverified_profit',f.annual_q) | unresolved('unverified_profit',f.prior_q))))
    bp_conflict = unresolved('unverified_equity',f.quarter)
    f.loc[ep_conflict,'parent_ttm'] = np.nan
    f.loc[bp_conflict,'ordinary_book'] = np.nan
    f.loc[ep_conflict,'ep_state'] = 'amount_changed_without_version_evidence'
    f.loc[bp_conflict,'bp_state'] = 'amount_changed_without_version_evidence'
    f = f.rename(columns={'parent_ttm':'parent_profit_ttm_cny_checked',
                          'ordinary_book':'ordinary_book_cny_checked',
                          'official_day':'disclosure_date', 'version':'report_version_date'})
    f = f[['stock_code','quarter','disclosure_date','report_version_date',
           'parent_profit_ttm_cny_checked','ordinary_book_cny_checked','ep_state','bp_state',
           'report_adjustment_observed','ep_annual_csmar_date']].copy()
    f = f.rename(columns={'parent_profit_ttm_cny_checked':'parent_profit_ttm_cny',
                          'ordinary_book_cny_checked':'ordinary_book_cny'})
    f['report_period'] = pd.PeriodIndex(f.pop('quarter').astype('string').str.upper(), freq='Q').end_time.normalize()
    current = caps.loc[caps.cap_day.eq(pd.Timestamp(day))].rename(columns={'market_cap':'market_cap_cny'})
    f = f.merge(current.drop(columns=['cap_day']), on='stock_code', how='left', validate='one_to_one')
    f['market_cap_reason'] = f.market_cap_reason.fillna('missing')
    f['market_cap_cny'] = pd.to_numeric(f.market_cap_cny)
    failed = failed or {}
    source_failed = f.stock_code.isin(failed)
    edition_conflict = (f.ep_state.eq('amount_changed_without_version_evidence') |
                        f.bp_state.eq('amount_changed_without_version_evidence'))
    f['finance_checked'] = ~(source_failed | edition_conflict)
    f['finance_check_reason'] = f.stock_code.map(failed).astype('string').fillna('version_keys_and_disclosures_checked')
    f.loc[edition_conflict & ~source_failed,'finance_check_reason'] = 'amount_changed_without_version_evidence'
    f.loc[source_failed,['ordinary_book_cny','parent_profit_ttm_cny']] = np.nan
    f.loc[source_failed,['bp_state','ep_state']] = 'source_check_pending'
    supplemented = f.parent_profit_ttm_cny.notna() & f.ep_annual_csmar_date.notna()
    f.loc[supplemented,'ep_state'] = 'verified_parent_ttm_csmar_annual_date'
    for name, archive in [('filings_received_at', reports), ('disclosures_received_at', disclosures)]:
        received = archive.groupby('symbol').received_at.max().reindex(f.stock_code)
        f[name] = pd.to_datetime(received, utc=True).set_axis(f.index)
    f['ep'] = f.parent_profit_ttm_cny / f.market_cap_cny
    f['bp'] = f.ordinary_book_cny / f.market_cap_cny
    present = f[['market_cap_cny','parent_profit_ttm_cny','ordinary_book_cny']].notna().sum(axis=1)
    f['finance_status'] = np.select([present.eq(3), present.eq(0)], ['complete','missing'], default='partial')
    f['trade_date'] = pd.Timestamp(day)
    f['finance_checked_at'] = pd.Timestamp(checked_at)
    return f


def collect_finance_range(settings, pools):
    """Collect only requested close dates. Each value is (one row per stock, provenance)."""
    if not pools:
        return {}
    for day, codes in pools.items():
        if date.fromisoformat(day).isoformat() != day or not codes or len(set(codes)) != len(codes):
            raise ValueError('closing_finance_invalid_pool')
    reader = PublicationReader(settings)
    reviews = _reviews(settings)
    root = settings.reports / 'closing_finance_v1'
    cached = list(root.glob('????-??-??/*/manifest.json'))
    cap_refs = []
    for p in cached:
        for ref in reader.json(file_reference(settings, p))['cap_receipts']:
            if ref not in cap_refs:
                cap_refs.append(ref)
    caps, cap_refs, cap_errors = get_caps(settings, reader, pools, reviews, cap_refs)
    anchor, books, proofs = _book_sources(settings, reader, min(pools))
    identities = _identity_history(reader, reviews, anchor)
    result = {}
    for _, group in groupby(sorted(pools), key=_quarter):
        days = list(group)
        end = days[-1]
        codes = set().union(*(pools[day] for day in days))
        date_checked, covered, reports, disclosures, seed = _load_ledger(reader, reviews, cached, end)
        needed = codes if not date_checked or date_checked < end else codes - covered
        checks, changed, failed = [], 0, {}
        if needed:
            reports, disclosures, checks, changed, failed = update_filings(
                settings, reader, end, needed, reports, disclosures)
        stamp = actual_now().isoformat()
        dest = root / end / uuid4().hex
        dest.mkdir(parents=True, exist_ok=False)
        select = reports.symbol.isin(codes)
        filings_ref = save_frame(settings, dest, 'versions', reports.loc[select])
        select = disclosures.symbol.isin(codes)
        disclosure_ref = save_frame(settings, dest, 'disclosures', disclosures.loc[select])
        ref = save_json(settings, dest, 'manifest', dict(kind='closing_finance_v1', through=end,
            checked_at=stamp, codes=sorted(codes-failed.keys()), pending_codes=failed,
            versions=filings_ref, disclosure_dates=disclosure_ref,
            seed=seed, version_checks=checks, amount_refresh_codes=changed, cap_receipts=cap_refs,
            mode='historical_close_review', **proofs))
        for day in days:
            pending = {s:reason for s,reason in failed.items() if s in pools[day]
                       and not (date_checked and day <= date_checked and s in covered)}
            f = daily_finance(day, pools[day], _verified_ids(identities,day), reports, disclosures,
                              anchor, books, caps, stamp, pending)
            check_keys(f, ['stock_code', 'trade_date'])
            cap_retry = bool(cap_errors[day] or f.market_cap_reason.eq('missing').any())
            retry_codes = {s for s,reason in pending.items() if reason != 'previously_observed_version_withdrawn_on_recheck'}
            result[day] = f, dict(source=ref, checked_at=stamp, historical_reconstruction=True,
                                  retry_pending=bool(retry_codes) or cap_retry,
                                  finance_retry_codes=len(retry_codes), cap_retry_pending=cap_retry,
                                  cap_failed_codes=len(cap_errors[day]),
                                  counts={k:int(f[k].notna().sum()) for k in
                                          ('market_cap_cny','parent_profit_ttm_cny','ordinary_book_cny','ep','bp')})
    return result
