"""Publish a sparse research supplement to the immutable V9 financial panel."""
from pathlib import Path

import duckdb

from .infra.hashing import fingerprint
from .config import PROJECT_ROOT
from .csmar_indicator_history import checkpoint
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .ml_complete_queue import CONNECT, RELEASE as V9, bind_ref, read
from .ml_disclosure_queue import V4, V6
from .ml_finance_panel import FEATURE_NAMES
from .profit_pilot_filings import audit_pilot_filings
from .profit_pilot_queue import build_queue, historical_components, select_baseline
from .infra.publication import PublicationReader
from .style_panel import save


POLICY = PROJECT_ROOT / 'config/profit_pilot_v1.json'
RELEASE = PROJECT_ROOT / 'config/profit_pilot_release_v1.json'
NAME = 'profit_pilot_v1'
FACTORS = ('ep', 'parent_roe_ttm', 'roa_ttm')
POOLS = ('all', 'price_volume')


def baseline(reader):
    policy, pins = read(POLICY), read(V9)
    if (pins.get('published') is not True or pins['panel']['sha256'] != policy['v9_panel_sha256']
            or pins['evidence']['sha256'] != policy['v9_evidence_sha256']):
        raise ValueError('Profit pilot requires its original, published V9 baseline')
    months = reader.json(pins['panel'])['months']
    if len(months) != policy['months']:
        raise ValueError('Unexpected V9 monthly scope')
    return pins, months


def implementation(*names):
    return {name: sha256(Path(__file__).with_name(name + '.py')) for name in names}


def publish_filing_review(settings):
    reader = PublicationReader(settings)
    pins, _ = baseline(reader)
    deps = dict(policy=sha256(POLICY), panel=pins['panel'], evidence=pins['evidence'],
                filings=pins['filings'], implementation=implementation('profit_pilot_filings','profit_pilot_queue'))
    folder = settings.reports / NAME / 'filing_review' / fingerprint(deps)
    outputs = ('pilot_selection', 'pilot_missing_components', 'pilot_filing_trace_review',
               'pilot_filing_field_review', 'pilot_filing_checks', 'pilot_filing_intervals',
               'pilot_filing_resolved_guards', 'pilot_filing_interval_guards', 'filing_approved_fy')

    def produce(out):
        with duckdb.connect(config=CONNECT) as con:
            build_queue(con, reader, pins, read(POLICY)['selection_limit'])
            if con.execute('SELECT count(*) FROM component_conflicts').fetchall()[0][0]:
                raise ValueError('Pilot historical component conflict')
            audit_pilot_filings(con, reader, pins)
            paths = {name: out / (name + '.parquet') for name in outputs}
            for name, path in paths.items():
                save(con, 'FROM ' + name + ' ORDER BY ALL', path)
            counts = {name: con.execute('SELECT count(*) FROM ' + name).fetchall()[0][0] for name in outputs}
            counts['eligible_pure_days'] = con.execute('SELECT sum(eligible_days) FROM pilot_selection').fetchall()[0][0]
            return paths, counts

    with exclusive_file_lock(settings.state / (NAME + '-filings.lock')):
        checkpoint(settings, reader, folder, deps, produce)
    return file_reference(settings, folder / 'manifest.json')


def numbered(con, reader, name, ref):
    con.read_parquet(str(reader.file(ref)), file_row_number=True).project(
        '* EXCLUDE(file_row_number),file_row_number AS ord').create_view(name, replace=True)


def bind_projection(con, reader, months, filing_ref, structured_ref):
    review, structured = reader.json(filing_ref), reader.json(structured_ref)
    bind_ref(con, reader, 'top50', review['outputs']['pilot_selection'])
    bind_ref(con, reader, 'printed_profits', review['outputs']['filing_approved_fy'])
    bind_ref(con, reader, 'dated_profits', structured['outputs']['approved_fy'])
    cols = 'sid,part,term,pub,last_day,amt,route,witness'
    con.execute(f'CREATE TEMP VIEW approved_fy AS SELECT {cols} FROM dated_profits UNION ALL '
                f'SELECT {cols} FROM printed_profits')
    all_gaps = [str(reader.file(reader.json(ref)['outputs']['gap_decisions'])) for ref in months.values()]
    con.read_parquet(all_gaps, union_by_name=True).create_view('gaps', replace=True)
    select_baseline(con, read(POLICY)['selection_limit'])
    mismatch = con.execute('SELECT count(*) FROM ((FROM pilot_selection EXCEPT FROM top50) '
                           'UNION ALL (FROM top50 EXCEPT FROM pilot_selection))').fetchall()[0][0]
    if mismatch:
        raise ValueError('Frozen top-50 ranking mismatch')
    bind_ref(con, reader, 'pieces', reader.json(read(V4)['periods'])['outputs']['components'])
    versions = reader.json(read(V6)['versions'])['outputs']
    bind_ref(con, reader, 'scope_events', versions['comparison_guards'])
    bind_ref(con, reader, 'v6_review', versions['assessment'])
    con.execute("""CREATE TEMP TABLE guards9 AS SELECT security_id,part period,pub,scope_change wide FROM scope_events
        UNION SELECT security_id,review_period,pub,scope_change FROM scope_events
        UNION SELECT security_id,part,first_day,true FROM v6_review WHERE initial_decision='two_accounting_bases'""")


def project(con, reader, month, ref, out):
    from .profit_pilot_projection import project_month
    manifest = reader.json(ref)
    outputs = manifest['outputs']
    for name in ('model_features','financial_inputs'):
        numbered(con, reader, name, outputs[name])
    for name in ('amount_delta','repair_amounts'):
        bind_ref(con, reader, name, outputs[name])
    bind_ref(con, reader, 'context', reader.json(manifest['dependencies']['queue'])['outputs']['context'])
    bind_ref(con, reader, 'gaps', outputs['gap_decisions'])
    con.execute("""CREATE OR REPLACE TEMP TABLE pilot_selection AS SELECT DISTINCT security_id,report_period
        FROM financial_inputs f WHERE EXISTS(SELECT 1 FROM approved_fy a WHERE a.sid=f.security_id
        AND year(f.report_period)=year(a.part)+1 AND month(f.report_period) IN (3,6,9)
        AND a.pub<f.trade_date AND (a.last_day IS NULL OR f.trade_date<=a.last_day))""")
    historical_components(con)
    con.execute('CREATE OR REPLACE TEMP VIEW pilot_components AS FROM month_components')
    original_routes = [row[0] for row in con.execute('SELECT DISTINCT route FROM printed_profits').fetchall()]
    project_month(con, original_routes=original_routes)
    paths = {name: out / (name + '.parquet') for name in ('profit_factor_changes','profit_amount_updates')}
    for name, path in paths.items():
        save(con, 'FROM ' + name + ' ORDER BY ord,' + ('factor' if name=='profit_factor_changes' else 'family'), path)
    counts = {name: con.execute('SELECT count(*) FROM ' + name).fetchall()[0][0] for name in paths}
    return paths, counts


def publish_panel(settings, structured_ref, filing_ref):
    reader = PublicationReader(settings)
    pins, months = baseline(reader)
    deps = dict(policy=sha256(POLICY), panel=pins['panel'], structured=structured_ref, filings=filing_ref,
                implementation=implementation('profit_pilot','profit_pilot_queue','profit_pilot_projection'))
    folder = settings.mart / NAME / fingerprint(deps)
    with exclusive_file_lock(settings.state / (NAME + '-panel.lock')), duckdb.connect(config=CONNECT) as con:
        bind_projection(con, reader, months, filing_ref, structured_ref)
        refs = {}
        for month, ref in sorted(months.items()):
            dest = folder / month
            checkpoint(settings, reader, dest, dict(run=fingerprint(deps), month=month, v9=ref),
                       lambda out: project(con, reader, month, ref, out))
            refs[month] = file_reference(settings, dest / 'manifest.json')
        def index(out):
            from .infra.artifacts import json_new
            path = out / 'months.json'
            json_new(path, refs)
            return {'months': path}, {'months': len(refs)}
        checkpoint(settings, reader, folder, deps, index)
    return file_reference(settings, folder / 'manifest.json')


def merged_month(con, reader, original, supplement):
    """Bind the unchanged V9 columns and fill exclusively accepted formerly-null cells in original order."""
    numbered(con, reader, 'base_features', reader.json(original)['outputs']['model_features'])
    bind_ref(con, reader, 'pilot_changes', reader.json(supplement)['outputs']['profit_factor_changes'])
    bad, duplicate = con.execute("""SELECT count(*) FILTER(WHERE old_value IS NOT NULL OR NOT isfinite(new_value)
        OR new_value IS NULL OR factor NOT IN ('ep','parent_roe_ttm','roa_ttm')),
        count(*)-count(DISTINCT(ord,factor)) FROM pilot_changes""").fetchall()[0]
    if bad or duplicate:
        raise ValueError('Invalid or repeated pilot feature patch')
    checks = ' OR '.join(f"(p.factor='{k}' AND b.{FEATURE_NAMES[k]} IS NOT NULL)" for k in FACTORS)
    if con.execute(f"""SELECT count(*) FROM pilot_changes p LEFT JOIN base_features b USING(ord,security_id,stock_code,trade_date)
        WHERE b.ord IS NULL OR {checks}""").fetchall()[0][0]:
        raise ValueError('Pilot patch changes a V9 value or has a mismatched candidate key')
    pivot = ','.join(f"max(new_value) FILTER(WHERE factor='{k}') AS {k}" for k in FACTORS)
    fill = ','.join(f'coalesce(b.{FEATURE_NAMES[k]},p.{k}) AS {FEATURE_NAMES[k]}' for k in FACTORS)
    con.execute(f"""CREATE OR REPLACE TEMP VIEW pilot_features AS WITH p AS
        (SELECT ord,{pivot} FROM pilot_changes GROUP BY ord)
        SELECT b.* REPLACE({fill}) FROM base_features b LEFT JOIN p USING(ord)""")


def load_month(settings, month, release=None, *, price_volume_only=False, view='model_features'):
    reader = PublicationReader(settings)
    _, base = baseline(reader)
    if month not in base or view not in ('model_features','financial_inputs'):
        raise ValueError('Unknown month or view in the profit pilot release')
    ref = release or read(RELEASE)['panel']
    manifest = reader.json(ref)
    if manifest['dependencies']['panel'] != read(V9)['panel']:
        raise ValueError('Mismatched overlay baseline')
    new = reader.json(manifest['outputs']['months'])
    with duckdb.connect(config=CONNECT) as con:
        if view=='model_features':
            merged_month(con, reader, base[month], new[month])
            relation='pilot_features'
        else:
            numbered(con, reader, 'base_money',reader.json(base[month])['outputs']['financial_inputs'])
            bind_ref(con, reader, 'updates',reader.json(new[month])['outputs']['profit_amount_updates'])
            con.execute("""CREATE TEMP VIEW pilot_money AS WITH p AS (SELECT ord,security_id,stock_code,trade_date,
                report_period,max(new_final) FILTER(WHERE family='parent') AS parent_ttm,
                max(new_final) FILTER(WHERE family='consolidated') AS net_ttm FROM updates GROUP BY ALL)
                SELECT b.* REPLACE(coalesce(b.parent_profit_ttm_cny,p.parent_ttm) AS parent_profit_ttm_cny,
                    coalesce(b.consolidated_profit_ttm_cny,p.net_ttm) AS consolidated_profit_ttm_cny)
                FROM base_money b LEFT JOIN p USING(ord,security_id,stock_code,trade_date,report_period)""")
            relation='pilot_money'
        where = ' WHERE price_volume_valid' if price_volume_only else ''
        return con.execute('SELECT * EXCLUDE(ord) FROM '+relation+where+' ORDER BY ord').fetchdf()
