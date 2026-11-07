"""Apply date-local closing-balance holds and compare both releases on every original signal key."""
from collections import Counter
from pathlib import Path
import uuid

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .financial_exploration import inputs
from .financial_exploration_dataset import make_events,save
from .financial_exploration_panel import build_panel
from .financial_filing_subjects import read
from .financial_repair_audit import BASE,POLICY
from .lake import json_new,sha256
from .locking import exclusive_file_lock
from .market_month import file_reference


def revised_query():
    # first_value is restricted to the past. A later strict filing never releases an earlier date.
    return """WITH joined AS (SELECT f.*,c.root AS new_root,c.amount AS established_close,
        (f.field='total_assets' AND right(f.report_period,1)='4') AS annual_asset FROM original f
        LEFT JOIN findings c USING(security_id,report_period,field,day)), bits AS (SELECT *,
        first_value(CASE WHEN annual_asset AND NOT bad_date AND NOT same_day_conflict AND balance_ok
            AND list_contains(supplier_flags,0) THEN native_value END IGNORE NULLS) OVER hist AS initial_close,
        last_value(CASE WHEN new_root IS NOT NULL THEN established_close END IGNORE NULLS) OVER hist AS proved_close,
        last_value(CASE WHEN new_root IS NOT NULL THEN day END IGNORE NULLS) OVER hist AS proved_on,
        last_value(CASE WHEN strict_status='valid' THEN strict_value END IGNORE NULLS) OVER hist AS last_official,
        last_value(CASE WHEN strict_status='valid' THEN day END IGNORE NULLS) OVER hist AS official_day,
        last_value(CASE WHEN strict_status='valid' THEN '' WHEN strict_action='quarantined' OR strict_status IN
            ('same_day_field_conflict','balance_identity_failed','independent_check_failed') THEN strict_status END IGNORE NULLS)
            OVER hist AS filing_guard FROM joined WINDOW hist AS
            (PARTITION BY security_id,report_period,field ORDER BY day ROWS UNBOUNDED PRECEDING)),
        ruled AS (SELECT *, CASE
          WHEN new_root IS NOT NULL THEN 'documented_'||new_root
          WHEN proved_on IS NOT NULL AND (official_day IS NULL OR official_day<=proved_on) THEN
            CASE WHEN coalesce(same_day_conflict,false) OR proved_close IS NULL OR native_value IS NULL OR
                abs(native_value-proved_close)>.011 THEN 'documented_period_close_unresolved' ELSE '' END
          WHEN annual_asset AND supplier_flags=[1] AND initial_close IS NOT NULL AND native_value IS NOT NULL
            AND abs(native_value-coalesce(last_official,initial_close))>.011 THEN 'comparative_close_basis_unresolved'
          ELSE '' END AS repair_guard FROM bits)
        SELECT * EXCLUDE(initial_close,proved_close,proved_on,last_official,official_day,filing_guard,annual_asset),
          CASE WHEN strict_status='valid' AND new_root IS NULL AND NOT coalesce(same_day_conflict,false) THEN
                CASE WHEN field_guard IS DISTINCT FROM 'sample_field_discrepancy' THEN field_guard
                     WHEN proved_on IS NOT NULL AND strict_value IS NOT NULL AND abs(proved_close-strict_value)<=.011
                     THEN '' ELSE field_guard END
            WHEN coalesce(filing_guard,'')<>'' THEN filing_guard
            WHEN repair_guard<>'' THEN repair_guard
            WHEN field_guard='sample_field_discrepancy' AND proved_on IS NOT NULL AND native_value IS NOT NULL
               AND abs(proved_close-native_value)<=.011 THEN ''
            ELSE field_guard END AS effective_guard FROM ruled"""


def collects(reader,quality):
    indexed={}
    for ref in quality['packages']:
        package=reader.json(ref)
        for c in package['special']:
            if c['field']!='total_assets' or c['second_read']!='matched_original' and not c['transition']:
                continue
            if c['root'] not in ('supplier_adjusted_opening_under_year_end','confirmed_amount_difference_cause_unknown',
                    'same_day_official_statements_disagree','supplier_matches_cofiled_opening_policy_unconfirmed',
                    'prior_close_reprinted_latest_supplier_differs','first_or_changed_event_absent'):
                continue
            key=c['security_id'],c['period'],c['field'],c['day']
            indexed.setdefault(key,[]).append(c)
    return indexed


def build_revision(settings,quality_paths):
    spec,strict,reader,_,_,_,_=inputs(settings)
    base=read(BASE); core=reader.json(base['core']);frame=reader.json(base['frame'])
    deps=dict(source=base['core'],strict_mart=strict['mart'],frame=base['frame'],policy=sha256(POLICY),
              samples=[file_reference(settings,p) for p in quality_paths],implementation=sha256(__file__),
              event_engine=sha256(Path(__file__).with_name('financial_exploration_dataset.py')))
    root=settings.core/'financial_exploratory_v2'/fingerprint(deps)
    root.mkdir(parents=True,exist_ok=True); dest=root/'manifest.json'
    with exclusive_file_lock(root/'build.lock'):
        if not dest.exists():
            findings={}
            for p in quality_paths:
                for k,vs in collects(reader,read(p)).items():
                    findings.setdefault(k,[]).extend(vs)
            rows=[]
            for (sid,q,f,d),vs in sorted(findings.items()):
                amounts={c['original_cny'] for c in vs}
                roots={c['root'] for c in vs}
                trusted=len(amounts)==1 and 'same_day_official_statements_disagree' not in roots
                rows.append(dict(security_id=sid,report_period=q,field=f,day=d,root='+'.join(sorted(roots)),
                    amount=next(iter(amounts)) if trusted else None,evidence='|'.join(sorted({c['pdf_sha256']+':'+str(c['page']) for c in vs}))))
            run=root/('run-'+uuid.uuid4().hex);run.mkdir()
            field=run/'field_events.parquet'; events=run/'factor_events.parquet'
            with duckdb.connect(config={'threads':3,'memory_limit':'3GB'}) as con:
                con.read_parquet(str(reader.file(core['outputs']['field_events']))).create_view('original')
                con.register('proof_rows',pd.DataFrame(rows,columns=['security_id','report_period','field','day','root','amount','evidence']))
                con.execute('CREATE TEMP TABLE findings AS SELECT * REPLACE(day::DATE AS day,amount::DOUBLE AS amount) FROM proof_rows')
                con.execute('CREATE TEMP VIEW verdicts AS '+revised_query())
                save(con,"SELECT * EXCLUDE(field_guard,effective_guard),field_guard AS v1_guard,effective_guard AS field_guard FROM verdicts ORDER BY security_id,day,report_period,field",field)
                checks=con.execute("""SELECT count(*) AS field_days,count(*) FILTER(WHERE coalesce(field_guard,'')<>coalesce(effective_guard,'')) AS changed,
                    count(distinct security_id) FILTER(WHERE coalesce(field_guard,'')<>coalesce(effective_guard,'')) AS issuers,
                    count(distinct (security_id,report_period)) FILTER(WHERE coalesce(field_guard,'')<>coalesce(effective_guard,'')) AS issuer_periods,
                    count(*) FILTER(WHERE new_root IS NOT NULL) AS evidence_events FROM verdicts""").df().iloc[0].to_dict()
                if len(findings)!=checks['evidence_events']:
                    raise ValueError('official event missing from existing timeline: add a dated event before publishing')
                summary=con.execute("""SELECT substr(report_period,1,4) AS year,repair_guard,count(*) AS field_days,
                    count(distinct security_id) AS issuers FROM verdicts WHERE repair_guard<>'' GROUP BY ALL ORDER BY ALL""").df().to_dict('records')
                make_events(con,field,events,spec)
            json_new(dest,dict(kind='financial_exploratory_core_v2',dependencies=deps,
                outputs=dict(field_events=file_reference(settings,field),factor_events=file_reference(settings,events),inventory=core['outputs']['inventory']),
                checks={k:int(x) for k,x in checks.items()},by_reason_year=summary,raw_amounts_rewritten=0,
                usage='exploratory; native amounts immutable; field_guard and unchanged v3 rules control effective use',prospective_records=0))
    # Same schema and panel engine; new immutable path is derived from the new Core SHA.
    return dest,build_panel(settings,dest,frame,strict,spec)


def compare(settings,mart_path,reader):
    base=read(BASE)
    old=reader.json(base['dataset']);new=read(mart_path)
    if set(old['months'])!=set(new['months']) or len(old['months'])!=70:
        raise ValueError('70 monthly panels required')
    deps=dict(before=base['dataset'],after=file_reference(settings,mart_path),implementation=sha256(__file__))
    root=settings.reports/'financial_repair_impact_v2'/fingerprint(deps)
    root.mkdir(parents=True,exist_ok=True);dest=root/'manifest.json'
    with exclusive_file_lock(root/'build.lock'):
        if dest.exists():
            reader.file(read(dest)['monthly'])
            return dest
        results=[]
        with duckdb.connect(config={'threads':3,'memory_limit':'2GB'}) as con:
            for month in sorted(old['months']):
                for name,panel in [('v1',old),('v2',new)]:
                    con.read_parquet(str(reader.file(panel['months'][month]))).create_view(name,replace=True)
                if con.execute("""SELECT EXISTS(SELECT security_id,trade_date FROM v1 EXCEPT SELECT security_id,trade_date FROM v2)
                        OR (SELECT count(*) FROM v1)<>(SELECT count(*) FROM v2)
                        OR EXISTS(SELECT 1 FROM v1 JOIN v2 USING(security_id,trade_date) WHERE v1.stage<>v2.stage
                        OR v1.price_volume_valid IS DISTINCT FROM v2.price_volume_valid OR
                        v1.strict_profit IS DISTINCT FROM v2.strict_profit OR v1.strict_cash IS DISTINCT FROM v2.strict_cash)""").fetchone()[0]:
                    raise ValueError('frozen candidate, stage or strict field changed')
                for channel in ('supplier','tiered','delay4'):
                    for field in ('profit','cash'):
                        f=channel+'_'+field
                        sql=f"""WITH amounts AS (SELECT a.security_id,a.trade_date,a.stage,a.{f} AS x,b.{f} AS y
                            FROM v1 a JOIN v2 b USING(security_id,trade_date)), paired AS (SELECT *,
                            rank() OVER(PARTITION BY trade_date ORDER BY x NULLS LAST)+(count(*) OVER(PARTITION BY trade_date,x)-1)/2.0 AS full_x,
                            rank() OVER(PARTITION BY trade_date ORDER BY y NULLS LAST)+(count(*) OVER(PARTITION BY trade_date,y)-1)/2.0 AS full_y
                            FROM amounts), ranks AS (SELECT *,
                            rank() OVER(PARTITION BY trade_date ORDER BY x)+(count(*) OVER(PARTITION BY trade_date,x)-1)/2.0 AS rx,
                            rank() OVER(PARTITION BY trade_date ORDER BY y)+(count(*) OVER(PARTITION BY trade_date,y)-1)/2.0 AS ry
                            FROM paired WHERE x IS NOT NULL AND y IS NOT NULL), stats AS (SELECT stage,
                            count_if(rx<>ry) AS common_rank_changed,count_if(x<>y) AS common_values_changed,
                            max(abs(x-y)) AS max_abs_delta FROM ranks GROUP BY stage)
                            SELECT p.stage,count(*) AS candidates,count(x) AS before,count(y) AS after,
                            count_if(x IS NULL AND y IS NOT NULL) AS restored,count_if(x IS NOT NULL AND y IS NULL) AS isolated,
                            count(distinct security_id) FILTER(WHERE x IS DISTINCT FROM y) AS changed_issuers,
                            count_if(x IS NOT NULL AND y IS NOT NULL AND full_x<>full_y) AS admitted_pool_rank_changed,
                            quantile_cont(x,[.1,.5,.9]) AS distribution_before,quantile_cont(y,[.1,.5,.9]) AS distribution_after,
                            any_value(common_rank_changed) AS common_rank_changed,any_value(common_values_changed) AS common_values_changed,
                            any_value(max_abs_delta) AS max_abs_delta FROM paired p LEFT JOIN stats USING(stage) GROUP BY p.stage"""
                        results.extend(r | dict(month=month,channel=channel,factor=field) for r in con.execute(sql).df().to_dict('records'))
            path=root/('monthly-'+uuid.uuid4().hex+'.parquet')
            from .lake import parquet_new
            parquet_new(pd.DataFrame(results),path)
            # Global distinct counts cannot be summed across months.
            for name,panel in [('old_panel',old),('new_panel',new)]:
                con.read_parquet([str(reader.file(x)) for x in panel['months'].values()]).create_view(name)
            summary=con.execute("""SELECT count(*) AS candidates,count_if(a.supplier_profit IS NOT NULL AND a.supplier_cash IS NOT NULL) AS before_joint,
                count_if(b.supplier_profit IS NOT NULL AND b.supplier_cash IS NOT NULL) AS after_joint,
                count_if(a.supplier_profit IS DISTINCT FROM b.supplier_profit OR a.supplier_cash IS DISTINCT FROM b.supplier_cash) AS changed_days,
                count(distinct a.security_id) FILTER(WHERE a.supplier_profit IS DISTINCT FROM b.supplier_profit OR a.supplier_cash IS DISTINCT FROM b.supplier_cash) AS changed_issuers
                FROM old_panel a JOIN new_panel b USING(security_id,trade_date)""").df().iloc[0].to_dict()
        json_new(dest,dict(kind='financial_repair_impact_v2',dependencies=deps,summary={k:int(v) for k,v in summary.items()},
            monthly=file_reference(settings,path),status_distributions=[old['outputs']['reasons'],new['outputs']['reasons']]
            if 'reasons' in old['outputs'] else [old['outputs'],new['outputs']],return_data_read=False))
    return dest

