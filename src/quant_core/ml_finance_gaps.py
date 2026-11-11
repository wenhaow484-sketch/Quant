"""按实际未覆盖的证券日定位缺少的报表科目。一个证券日可缺多个组成项。"""
from pathlib import Path
import duckdb

from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_finance_plan import NS
from .replay_inputs import FrozenReader
from .style_coverage_sources import bind
from .style_panel import save

COMPONENTS={'ep':('parent0','parent_fy','parent4'),
            'parent_roe_ttm':('parent0','parent_fy','parent4','equity','equity_py'),
            'roa_ttm':('net0','net_fy','net4','assets','assets_py'),
            'cash_profit':('net0','ocf'),'leverage':('assets','liabilities'),'revenue_yoy':('income','income_py')}


def diagnose(settings,panel,periods,history):
    r=FrozenReader(settings)
    deps=dict(panel=panel,periods=periods,history=history,engine=sha256(Path(__file__)))
    folder=settings.reports/NS/'gaps'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':3,'memory_limit':'1900MB'}) as con:
            bind(con,'daily',[r.file(r.json(ref)['outputs']['audit']) for ref in r.json(panel)['months'].values()])
            bind(con,'components',[r.file(r.json(periods)['outputs']['components'])])
            h=r.json(history)
            for name in ('lookup_audit','evidence'):
                bind(con,name,[r.file(h['outputs'][name])])
            arms=[]
            for f in COMPONENTS:
                arms.append(f"""SELECT security_id,report_period period,h0_tick tick,'{f}' factor,price_volume_valid,
                    count(*) n FROM daily WHERE {f} IS NULL AND read_current GROUP BY ALL""")
            con.execute('CREATE TEMP TABLE daily_need AS '+' UNION ALL '.join(arms))
            role_map=','.join(f"('{f}','{key}')" for f,roles in COMPONENTS.items() for key in roles)
            con.execute(f"""CREATE TEMP VIEW detailed AS SELECT d.*,c.role,c.part,c.term,
                CASE WHEN NOT c.compatible THEN 'statement_scope_or_entity'
                     WHEN c.route='same_day_amount_conflict' THEN 'same_day_version_conflict'
                     WHEN raw.raw_present IS DISTINCT FROM true THEN 'csmar_amount_or_unique_row_missing'
                     WHEN raw.first_disclosure IS NULL THEN 'no_unique_actual_publication'
                     WHEN raw.first_disclosure>=d.tick THEN 'not_yet_disclosed'
                     WHEN raw.periodic IS DISTINCT FROM true THEN 'periodic_report_marker_missing'
                     WHEN raw.flag='1' OR raw.correction_rows>0 OR c.route='version_expired' THEN 'historical_revision_not_closed'
                     ELSE 'no_verified_amount_at_signal' END AS reason
                FROM daily_need d JOIN (VALUES {role_map}) roles(factor,role) USING(factor)
                JOIN components c ON (c.security_id,c.period,c.tick,c.role)=(d.security_id,d.period,d.tick,roles.role)
                LEFT JOIN lookup_audit raw ON (raw.security_id,raw.part,raw.term)=(c.security_id,c.part,c.term)
                WHERE c.amount IS NULL AND (month(d.period)<>12 OR c.role NOT IN ('parent_fy','parent4','net_fy','net4'))""")
            paths={k:out/(k+'.parquet') for k in ('component_gaps','evidence_counts','report_inventory','source_usage','blocked_examples')}
            save(con,"""SELECT p.pool,factor,role,reason,sum(n)::BIGINT AS affected_rows,
                count(DISTINCT(security_id,part,term)) AS unique_lookups FROM detailed
                CROSS JOIN (VALUES ('all'),('price_volume')) p(pool) WHERE pool='all' OR price_volume_valid
                GROUP BY ALL ORDER BY pool,factor,affected_rows DESC,role,reason""",paths['component_gaps'])
            save(con,"""SELECT route,count(*) evidence_events,count(distinct (security_id,part,term)) unique_keys
                FROM evidence GROUP BY route ORDER BY route""",paths['evidence_counts'])
            save(con,"""SELECT term,count(*) requested,count_if(raw_present) with_csmar_amount,
                count_if(first_disclosure IS NOT NULL) with_date,count_if(raw_present AND flag='1') with_correction,
                count_if(periodic) with_periodic_marker FROM lookup_audit GROUP BY term ORDER BY term""",paths['report_inventory'])
            # 按回查实际恢复的主期，列出使用到的所有组成项，权重不等于独立公告数。
            uses=[]
            for f in COMPONENTS:
                uses.append(f"""SELECT DISTINCT security_id,report_period period,h0_tick tick,'{f}' factor FROM daily
                    WHERE formula_{f} IS NULL AND {f} IS NOT NULL AND price_volume_valid AND read_current""")
            save(con,'WITH actual AS ('+' UNION ALL '.join(uses)+f""") SELECT a.factor,c.route,count(*) AS component_uses,
                count(DISTINCT(c.security_id,c.part,c.term,c.starts)) AS unique_versions FROM actual a
                JOIN (VALUES {role_map}) k(factor,role) USING(factor) JOIN components c
                ON (c.security_id,c.period,c.tick,c.role)=(a.security_id,a.period,a.tick,k.role)
                WHERE c.amount IS NOT NULL AND (month(a.period)<>12 OR c.role NOT IN ('parent_fy','parent4','net_fy','net4'))
                GROUP BY ALL ORDER BY factor,component_uses DESC""",paths['source_usage'])
            save(con,"""SELECT security_id,period,part,term,role,tick,factor,reason FROM detailed WHERE price_volume_valid
                QUALIFY row_number() OVER(PARTITION BY factor,reason ORDER BY tick,security_id,role)=1 ORDER BY factor,reason""",
                 paths['blocked_examples'])
            return paths,dict(aggregate_unit='security-days by component; may overlap')
    with exclusive_file_lock(settings.state/'ml-finance-v4-gaps.lock'):
        checkpoint(settings,r,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')
