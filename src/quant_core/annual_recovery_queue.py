"""Freeze the complete residual issuer list and the first local annual-report cohort."""
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_indicator_history import checkpoint
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_queue import CONNECT, bind_ref, read
from .ml_finance_panel import FEATURE_NAMES
from .profit_pilot import RELEASE as PILOT, baseline, merged_month
from .published_experiments import PublicationReader
from .style_panel import save


NAME = 'annual_recovery_v1'
RELEASE = PROJECT_ROOT / 'config/annual_recovery_release_v1.json'


def make_scope(con):
    con.execute("""CREATE TEMP TABLE scope AS SELECT d.* FROM diagnosed d
        WHERE original_status='catalog_original_read_field_unverified'
        AND NOT EXISTS(SELECT 1 FROM printed p WHERE (p.sid,p.part,p.term)=(d.sid,d.part,d.term))""")
    counts = con.execute("""SELECT count(DISTINCT sid),count(DISTINCT(sid,part)),count(*),
        count(DISTINCT(sid,part,carrier,term)) FROM scope""").fetchone()
    if counts != (170,196,690,690):
        raise ValueError('Frozen annual cohort differs from the registered 170 issuers / 196 years')


def publish_queue(settings):
    reader = PublicationReader(settings)
    v9, months = baseline(reader)
    pilot = read(PILOT)
    parent = reader.json(pilot['panel'])
    prior_months = reader.json(parent['outputs']['months'])
    if parent['dependencies']['panel'] != v9['panel'] or set(months)!=set(prior_months):
        raise ValueError('Pilot and V9 months do not match')
    deps = dict(v9=v9['panel'],pilot=pilot['panel'],diagnostics=pilot['evidence_gaps'],filings=pilot['filings'],
                engine=sha256(Path(__file__)), scope='all_eligible_missing_plus_local_annual_first')
    folder = settings.reports / NAME / 'queue' / fingerprint(deps)

    def produce(out):
        with duckdb.connect(config=CONNECT) as con:
            bind_ref(con,reader,'diagnosed',reader.json(pilot['evidence_gaps'])['outputs']['carrier_diagnostics'])
            bind_ref(con,reader,'printed',reader.json(pilot['filings'])['outputs']['filing_approved_fy'])
            make_scope(con)
            choose = ' '.join(f"WHEN '{k}' THEN f.{v}" for k,v in FEATURE_NAMES.items())
            for i,(month,ref) in enumerate(sorted(months.items())):
                merged_month(con,reader,ref,prior_months[month])
                outputs = reader.json(ref)['outputs']
                bind_ref(con,reader,'gaps',outputs['gap_decisions'])
                bind_ref(con,reader,'money',outputs['financial_inputs'])
                bind_ref(con,reader,'updates',reader.json(prior_months[month])['outputs']['profit_amount_updates'])
                rows = f"""SELECT ? month_key,g.ord,g.security_id,g.stock_code,g.trade_date,g.report_period,
                    g.price_volume_valid,g.factor,
                    CASE WHEN u.new_final IS NOT NULL AND g.factor='roa_ttm'
                      AND (m.assets_end_cny IS NULL OR m.assets_prior_end_cny IS NULL) THEN 'asset_endpoint_missing'
                    WHEN u.new_final IS NOT NULL AND g.factor='parent_roe_ttm'
                      AND (m.parent_equity_end_cny IS NULL OR m.parent_equity_prior_end_cny IS NULL)
                      THEN 'equity_endpoint_missing' ELSE g.reason END AS reason
                    FROM gaps g JOIN pilot_features f USING(ord,security_id,stock_code,trade_date)
                    LEFT JOIN updates u ON u.ord=g.ord AND (g.factor='roa_ttm' AND u.family='consolidated'
                        OR g.factor IN ('ep','parent_roe_ttm') AND u.family='parent')
                    JOIN money m ON (g.security_id,g.stock_code,g.trade_date)=(m.security_id,m.stock_code,m.trade_date)
                    WHERE g.disposition<>'recovered' AND NOT coalesce(isfinite(CASE g.factor {choose} END),false)"""
                con.execute(('CREATE TEMP TABLE pending AS ' if i==0 else 'INSERT INTO pending ')+rows,[month])
            con.execute("""CREATE TEMP TABLE issuers AS SELECT security_id,count(DISTINCT trade_date) eligible_missing_days,
                min(trade_date) first_missing_day,max(trade_date) last_missing_day,count(DISTINCT factor) affected_factors,
                EXISTS(SELECT 1 FROM scope s WHERE s.sid=p.security_id) has_priority_year
                FROM pending p WHERE price_volume_valid GROUP BY security_id""")
            stats = con.execute("""SELECT count(*),sum(eligible_missing_days),count_if(has_priority_year) FROM issuers""").fetchone()
            if stats!=(3203,612969,170) or con.execute("""SELECT count(*)-count(DISTINCT(month_key,ord,factor))
                FROM pending""").fetchone()[0]:
                raise ValueError('Residual list does not reconcile to the pilot baseline')
            paths={k:out/(k+'.parquet') for k in ('scope','issuers','pending')}
            for name,order in (('scope','sid,part,carrier,term'),('issuers','eligible_missing_days DESC,security_id'),
                               ('pending','month_key,ord,factor')):
                save(con,'FROM '+name+' ORDER BY '+order,paths[name])
            return paths,dict(eligible_issuers=stats[0],eligible_days=stats[1],first_batch_issuers=stats[2],
                              issuer_years=196,carrier_fields=690)
    with exclusive_file_lock(settings.state/(NAME+'-queue.lock')):
        checkpoint(settings,reader,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')
