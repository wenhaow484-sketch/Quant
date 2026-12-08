"""Strict, stock-by-stock completion checks for bounded native-minute collection."""

from collections import Counter

import duckdb

from . import data_api, minute_catalog
from .minute_quality import SUSPENDED
from .minute_readback import verify_files
from .minute_source import FIELDS, METHODS, build_plan, day_reference
from .provider import ProviderError
from .published_experiments import PublicationReader


def summary_issues(item, expected, adjustment):
    counts = item['coverage']
    accepted = counts.get('accepted', 0)
    gaps = {k: v for k, v in counts.items() if k not in SUSPENDED | {'accepted'} and v}
    if (expected <= 0 or item['expected'] != expected or sum(counts.values()) != expected
            or any(v < 0 for v in counts.values())):
        gaps['roster_count_mismatch'] = 1
    if item['securities'] != accepted or item['rows'] != 240 * accepted:
        gaps['price_row_count_mismatch'] = 1
    if adjustment == 'plain':
        for field in ('shares_verified', 'cny_verified'):
            if item[field] != accepted:
                gaps[field + '_mismatch'] = abs(accepted - item[field])
    return gaps


def inspect_day(settings, day, roster):
    published = minute_catalog.partitions(settings, day, day)
    report = dict(day=day, expected=len(roster), published=bool(published), complete=False, adjustments={})
    if not published:
        return report | {'issues': ['missing_partition']}
    part = published[0]
    try:
        return inspect_publication(settings, day, roster, part)
    except (KeyError, TypeError, ValueError, OSError, duckdb.Error) as exc:
        return report | {'issues': ['evidence_unreadable'], 'error_type': type(exc).__name__}


def inspect_publication(settings, day, roster, part):
    report = dict(day=day, expected=len(roster), published=True, complete=False, adjustments={})
    reader = PublicationReader(settings)
    manifest = reader.json(part['ref'])
    if manifest['trade_date'] != day or manifest['version'] != part['version']:
        return report | {'issues': ['catalog_reference_mismatch']}
    report['version'] = manifest['version']
    by_code = roster.set_index('stock_code')
    coverage = data_api.read_pinned_parquet(reader.file(manifest['files']['coverage']))
    issues = []
    inputs = manifest['inputs']
    if inputs.get('opening_review', {}).get('preferred_codes') or inputs.get('quote_observations'):
        issues.append('mixed_provider_publication')
    if (not coverage.trade_date.astype(str).eq(day).all() or not coverage.version.eq(manifest['version']).all()
            or not coverage.adjustment.isin(METHODS).all()):
        issues.append('coverage_scope_mismatch')
    for adjustment, method in METHODS.items():
        item = manifest['statistics'][adjustment]
        reasons = summary_issues(item, len(roster), adjustment)
        raw = inputs.get('raw', {}).get(adjustment, [])
        native = bool(raw)
        for ref in raw:
            receipt = reader.json(ref)
            if (receipt.get('method') != method or receipt.get('params', {}).get('fields') != FIELDS
                    or receipt['params'].get('start_date') != day.replace('-', '')
                    or receipt['params'].get('end_date') != day.replace('-', '')):
                native = False
                break
        if not native:
            reasons['native_source_not_confirmed' if raw else 'raw_receipts_missing'] = 1
        actual = coverage.loc[coverage.adjustment.eq(adjustment)].set_index('stock_code')
        if Counter(actual.status) != Counter(item['coverage']):
            reasons['coverage_summary_mismatch'] = 1
        examples = []
        if actual.index.has_duplicates or set(actual.index) != set(by_code.index):
            reasons['coverage_membership_mismatch'] = 1
            offending = set(actual.index[actual.index.duplicated()]) | set(actual.index).symmetric_difference(by_code.index)
            examples = sorted(offending)[:12]
        else:
            signed = by_code.loc[actual.index]
            accepted = actual.status.eq('accepted') & actual.n.eq(240) & ~signed.is_suspended.eq(True)
            if adjustment == 'plain':
                accepted &= actual.shares_verified.eq(True) & actual.cny_verified.eq(True)
            halted = actual.status.isin(SUSPENDED) & signed.is_suspended.eq(True) & actual.is_suspended.eq(True)
            valid = ((accepted | halted) & actual.security_id.eq(signed.security_id)
                     & actual.is_suspended.eq(signed.is_suspended)).fillna(False)
            if not valid.all():
                reasons['unresolved_stock_rows'] = int((~valid).sum())
                examples = sorted(actual.index[~valid])[:12]
        report['adjustments'][adjustment] = dict(accepted=item['coverage'].get('accepted', 0),
            suspended=sum(item['coverage'].get(status, 0) for status in SUSPENDED),
            rows=item['rows'], issues=reasons, stock_examples=examples)
    if not issues and not any(item['issues'] for item in report['adjustments'].values()):
        with duckdb.connect(config={'threads':2}) as db:
            verify_files(db, reader, manifest)
        report['complete'] = True
    report['issues'] = issues
    return report


def strict_run(settings, start, end, size, *, wait=False, max_days=None, retry_failed=False):
    from .minute_job import run

    plan = build_plan(settings, start, end, size)
    reports = {}
    rosters = {}
    for day, source in plan['days'].items():
        rosters[day] = day_reference(settings, day, source)
        reports[day] = inspect_day(settings, day, rosters[day])
    attempted = []
    interruption = None
    for day in sorted(reports, reverse=True):
        if reports[day]['complete'] or (max_days is not None and len(attempted) >= max_days):
            continue
        # Preserve an existing publication that cannot be validated as the native stream.
        if reports[day]['published'] and (reports[day].get('issues') or any(
                'native_source_not_confirmed' in item['issues'] for item in reports[day]['adjustments'].values())):
            continue
        attempted.append(day)
        try:
            result = run(settings, day, day, size, wait=wait, max_days=1,
                         retry_failed=retry_failed or reports[day]['published'], preserve_partial=True)
            if result.get('phase') in ('needs_review', 'waiting_quota', 'waiting_for_close'):
                interruption = {'day': day, 'category': result.get('category', result['phase'])}
        except ProviderError as exc:
            interruption = {'day': day, 'category': exc.category}
        except RuntimeError as exc:
            if str(exc) != '另一个写入进程持有此锁':
                raise
            interruption = {'day': day, 'category': 'writer_busy'}
        reports[day] = inspect_day(settings, day, rosters[day])
        if interruption:
            break
    pending = [day for day in sorted(reports) if not reports[day]['complete']]
    return dict(phase='incomplete' if pending else 'finished', complete=not pending,
                published_days=sum(day['published'] for day in reports.values()),
                verified_days=len(reports)-len(pending), pending_days=pending,
                attempted_days=attempted, interruption=interruption, days=reports)
