"""Freeze the three sets of outstanding stock-days against the annual supplement."""
from pathlib import Path

import duckdb

from .annual_recovery_queue import RELEASE as ANNUAL
from .annual_recovery_verify import KEY, bind_month, reject
from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_indicator_history import checkpoint
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_queue import CONNECT, bind_ref, read
from .profit_pilot import RELEASE as PILOT, baseline
from .published_experiments import PublicationReader
from .style_panel import save

NAME = 'target_recovery_v1'
RELEASE = PROJECT_ROOT / 'config/target_recovery_release_v1.json'
EXPECTED = {'profit_revenue': 164809, 'revenue': 4507, 'book': 63327}


def parent_months(reader):
    _, base = baseline(reader)
    pilot, annual = read(PILOT), read(ANNUAL)
    pilot_months = reader.json(reader.json(pilot['panel'])['outputs']['months'])
    annual_months = reader.json(reader.json(annual['panel'])['outputs']['months'])
    quality = reader.json(annual['quality'])
    if quality['dependencies']['panel'] != annual['panel'] or set(base) != set(annual_months) or set(base) != set(pilot_months):
        raise ValueError('Annual recovery parent versions differ')
    return {m: (ref, pilot_months[m], annual_months[m]) for m, ref in base.items()}


def select_targets(con):
    con.execute("""CREATE TEMP TABLE candidates AS WITH grouped AS (
        SELECT month_key,ord,security_id,stock_code,trade_date,report_period,price_volume_valid,
          string_agg(factor,',' ORDER BY factor) AS missing,
          max(reason) FILTER(WHERE factor='ep') AS ep_reason,
          max(reason) FILTER(WHERE factor='roa_ttm') AS roa_reason,
          max(reason) FILTER(WHERE factor='parent_roe_ttm') AS roe_reason,
          max(reason) FILTER(WHERE factor='revenue_yoy') AS revenue_reason,
          max(reason) FILTER(WHERE factor='bp') AS bp_reason
        FROM remaining GROUP BY ALL)
        SELECT *,CASE
          WHEN missing='ep,parent_roe_ttm,revenue_yoy,roa_ttm' AND ep_reason='parent_ttm_incomplete'
            AND roa_reason='consolidated_ttm_incomplete' AND revenue_reason='prior_revenue_missing' THEN 'profit_revenue'
          WHEN missing='revenue_yoy' AND revenue_reason IN ('prior_revenue_missing','current_revenue_missing') THEN 'revenue'
          WHEN missing='bp' AND bp_reason='ordinary_equity_scope_or_version' THEN 'book'
        END AS cohort FROM grouped""").fetchall()
    con.execute("""CREATE TEMP TABLE targets AS SELECT c.* FROM candidates c
        SEMI JOIN (SELECT DISTINCT security_id,report_period,cohort FROM candidates
                    WHERE price_volume_valid AND cohort IS NOT NULL) s USING(security_id,report_period,cohort)
        WHERE c.cohort IS NOT NULL""").fetchall()


def publish_queue(settings):
    reader = PublicationReader(settings)
    annual = read(ANNUAL)
    months = parent_months(reader)
    quality = reader.json(annual['quality'])
    deps = dict(parent=annual['panel'], quality=annual['quality'], engine=sha256(Path(__file__)))
    folder = settings.reports / NAME / 'queue' / fingerprint(deps)

    def produce(out):
        with duckdb.connect(config=CONNECT) as con:
            bind_ref(con, reader, 'remaining', quality['outputs']['remaining'])
            select_targets(con)
            counts = dict(con.execute('SELECT cohort,count(*) FROM targets WHERE price_volume_valid GROUP BY cohort').fetchall())
            if counts != EXPECTED:
                raise ValueError(f'Unexpected eligible target populations: {counts}')
            for i, (month, refs) in enumerate(sorted(months.items())):
                bind_month(con, reader, *refs)
                query = """SELECT t.month_key,t.cohort,t.missing,t.ep_reason,t.roe_reason,t.roa_reason,
                    t.bp_reason,t.revenue_reason,a.* FROM targets t JOIN annual_money a
                    USING(ord,security_id,stock_code,trade_date,report_period,price_volume_valid) WHERE t.month_key=?"""
                con.execute(('CREATE TEMP TABLE days AS ' if i == 0 else 'INSERT INTO days ') + query, [month]).fetchall()
            reject(con, 'SELECT 1 FROM days GROUP BY month_key,ord HAVING count(*)<>1', 'Duplicate target day')
            reject(con, 'SELECT month_key,ord FROM targets EXCEPT SELECT month_key,ord FROM days', 'Unmatched target day')
            paths = {k: out / (k+'.parquet') for k in ('days','cases')}
            save(con, 'FROM days ORDER BY month_key,ord', paths['days'])
            save(con, """SELECT cohort,security_id,report_period,count(*) AS days,count_if(price_volume_valid) AS eligible_days,
                min(trade_date)::DATE AS first_day,max(trade_date)::DATE AS last_day FROM days GROUP BY ALL ORDER BY 1,2,3""", paths['cases'])
            return paths, dict(eligible=counts, days=con.execute('SELECT count(*) FROM days').fetchall()[0][0])

    with exclusive_file_lock(settings.state/(NAME+'-queue.lock')):
        checkpoint(settings, reader, folder, deps, produce)
    return file_reference(settings, folder/'manifest.json')
