"""Publish daily workbench coverage from the accepted recovery ledger, outside the UI."""
from collections import Counter
from dataclasses import asdict
from pathlib import Path

import duckdb

from .infra.hashing import fingerprint
from .csmar_indicator_history import checkpoint
from .infra.artifacts import json_new
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .ml_complete_queue import CONNECT, RELEASE as V9, bind_ref, read
from .ml_finance_panel import FEATURE_NAMES
from .infra.publication import PublicationReader
from .target_recovery_queue import NAME, RELEASE
from .target_recovery_verify import verify_release
from .workbench_factors import factors_for_version
from .workbench_quality import summarize_rows


def finance_month(previous, counts, missing_days, expected, items):
    """Count every missing security-day once per factor, and once in the intersection."""
    calendar = dict(zip(previous['dates'], previous['totals'], strict=True))
    if len(calendar) != len(previous['dates']):
        raise ValueError('Repeated trading date')
    by_factor = Counter()
    rows = [(day, '@pool', '@ok', n) for day, n in calendar.items()]
    for day, key, reason, n in counts:
        if day not in calendar or key not in expected or not reason or n <= 0:
            raise ValueError('Unmatched financial gap')
        by_factor[day, key] += n
        rows.append((day, key, reason, n))
    for day, n in calendar.items():
        for f in items:
            ok = n - by_factor[day, f.key]
            if ok < 0:
                raise ValueError('More missing values than eligible securities')
            rows.append((day, f.key, '@ok', ok))
    daily, stats = summarize_rows(rows, items)
    total = sum(calendar.values())
    joint = total - missing_days
    for key, row in expected.items():
        actual = joint if key == 'all_eight' else stats[key]['ok']
        if (row['denominator'], row['after']) != (total, actual):
            raise ValueError('Monthly coverage differs from the accepted panel: ' + key)
    return daily, dict(total=total, joint=joint, factors=stats)


def build(settings):
    reader = PublicationReader(settings)
    release = read(RELEASE)
    verify_release(settings, release)
    audit = reader.json(release['quality'])
    panel = reader.json(release['panel'])
    months = reader.json(panel['outputs']['months'])
    v9 = read(V9)
    market_index = reader.json(v9['quality'])
    if (market_index['dependencies']['finance'] != v9['panel'] or
            set(market_index['months']) != set(months) or release['version'] != NAME):
        raise ValueError('Calendar or source version differs')
    items = [f for f in factors_for_version(NAME) if
             (f.source == 'finance' and FEATURE_NAMES.get(f.key) == f.column)
             or (f.source != 'finance' and market_index['series'].get(f.key) == asdict(f))]
    financial = [f for f in items if f.source == 'finance']
    series = {f.key: asdict(f) for f in items}
    deps = dict(finance=release['panel'], audit=release['quality'], market=market_index['dependencies']['market'],
                previous_index=v9['quality'], registry=fingerprint(series), engine=sha256(Path(__file__)))
    folder = settings.reports / NAME / 'workbench' / fingerprint(deps)
    parts = {}
    with exclusive_file_lock(settings.state / (NAME + '-workbench.lock')), duckdb.connect(config=CONNECT) as con:
        bind_ref(con, reader, 'gaps', audit['outputs']['residual'])
        book = reader.json(release['book'])
        bind_ref(con, reader, 'book_review', book['outputs']['remaining'])
        # Only the reviewed BP-only cohort has an additional, dated breakdown.
        con.execute("""CREATE TEMP TABLE remaining AS SELECT g.month_key,g.ord,g.trade_date,g.factor,
            coalesce(b.remaining_reason,g.reason) AS reason FROM gaps g LEFT JOIN book_review b
            ON g.factor='bp' AND g.reason='ordinary_equity_scope_or_version' AND
            (g.month_key,g.ord,g.security_id,g.trade_date)=(b.month_key,b.ord,b.security_id,b.trade_date)
            WHERE g.price_volume_valid""").fetchall()
        for month, ref in sorted(months.items()):
            prior_ref = market_index['months'][month]
            def produce(out):
                old = reader.json(prior_ref)
                previous = reader.json(old['outputs']['daily'])
                expected = {r['factor']: r for r in reader.json(ref)['statistics']['coverage']
                            if r['pool'] == 'price_volume'}
                counts = con.execute("""SELECT trade_date::DATE::VARCHAR,factor,reason,count(*)
                    FROM remaining WHERE month_key=? GROUP BY ALL""", [month]).fetchall()
                missing_days = con.execute('SELECT count(DISTINCT ord) FROM remaining WHERE month_key=?',
                                           [month]).fetchall()[0][0]
                daily, stats = finance_month(previous, counts, missing_days, expected, financial)
                for f in items:
                    if f.source == 'finance':
                        continue
                    daily['factors'][f.key] = previous['factors'][f.key]
                    stats['factors'][f.key] = old['statistics']['factors'][f.key]
                path = out / 'days.json'
                json_new(path, daily)
                return {'daily': path}, stats
            dest = folder / month
            checkpoint(settings, reader, dest, dict(run=fingerprint(deps), month=ref, previous=prior_ref), produce)
            parts[month] = file_reference(settings, dest / 'manifest.json')
        manifest = dict(kind='workbench_factor_quality_v1', dependencies=deps, months=parts, series=series,
                        coverage=panel['outputs']['summary'], audit_summary=audit['outputs']['audit'])
        path = folder / 'manifest.json'
        if not path.exists():
            json_new(path, manifest)
        if read(path) != manifest:
            raise ValueError('Existing workbench publication has conflicting references')
    return file_reference(settings, path)
