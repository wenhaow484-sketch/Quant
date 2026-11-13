"""V8. Recover the exact missing monetary components of the V7 current-period features."""
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_coverage_panel import calculate
from .ml_coverage_queue import RELEASE as V7, PERIODS, ROLES, V4, V6, baseline, bind_ref, bind_shared, prior_releases
from .ml_finance_panel import FEATURE_NAMES
from .published_experiments import PublicationReader
from .style_panel import KEY, save

NAME = 'ml_disclosure_recovery_v8'
RELEASE = PROJECT_ROOT / 'config/ml_disclosure_release_v8.json'
TARGETS = ('ep', 'parent_roe_ttm', 'roa_ttm')
TERMS = ('parent_profit', 'profit', 'parent_equity', 'assets')
ROLES8 = {k:v for k,v in ROLES.items() if v[0] in TERMS}
CONNECT = {'threads':3, 'memory_limit':'2600MB'}


def shared(c, r, pins):
    panels = prior_releases(r)
    bind_shared(c,r,panels)
    ev = r.json(pins['evidence'])['outputs']
    for table,key in [('previous_proofs','proofs'),('clocks','clock_audit'),('market','market_audit')]:
        bind_ref(c,r,table,ev[key])
    return panels


def month_state(c,r,panels,month,reference):
    month_v7 = r.json(reference)
    outputs = month_v7['outputs']
    baseline(c,r,panels,month)
    bind_ref(c,r,'previous_use',outputs['component_use'])
    c.execute("""CREATE OR REPLACE TEMP VIEW uses AS SELECT u.ord,u.role,p.amt FROM previous_use u
        JOIN previous_proofs p USING(security_id,part,term,pub,route)""")
    calculate(c)
    bind_ref(c,r,'v7_features',outputs['model_features'])
    discrepancy=' OR '.join(f's.{k} IS DISTINCT FROM f.{v}' for k,v in FEATURE_NAMES.items())
    expected=month_v7['statistics']['rows']
    n,wrong=c.execute(f'SELECT count(*),count_if({discrepancy}) FROM scored s JOIN v7_features f USING({KEY})').fetchone()
    if n!=expected or wrong:
        raise ValueError('V7 component reconstruction mismatches '+month)
    return month_v7


def slots_sql():
    needs={'parent_profit':'parent_final IS NULL AND (ep IS NULL OR parent_roe_ttm IS NULL)',
           'profit':'net_final IS NULL AND roa_ttm IS NULL',
           'parent_equity':'parent_roe_ttm IS NULL','assets':'roa_ttm IS NULL'}
    items=[]
    for role,(term,offset) in ROLES8.items():
        is_prior_flow=term in ('parent_profit','profit') and offset!='cur'
        when=f'({needs[term]}) AND {role} IS NULL'
        if is_prior_flow:
            when+=' AND month(report_period)<>12'
        items.append(f"('{role}','{term}',{PERIODS[offset]}, {when})")
    return ','.join(items)


def plan(settings):
    r=PublicationReader(settings)
    pins=read(V7)
    panel=r.json(pins['panel'])
    deps=dict(v7=pins['panel'],evidence=pins['evidence'],engine=sha256(Path(__file__)))
    path=settings.reports/NAME/'queue'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config=CONNECT) as c:
            panels=shared(c,r,pins)
            c.execute("""CREATE TEMP TABLE monthly(security_id VARCHAR,report_period DATE,kind VARCHAR,role VARCHAR,
                term VARCHAR,part DATE,lo DATE,hi DATE,n BIGINT,eligible BIGINT)""")
            for month,ref in sorted(panel['months'].items()):
                month_state(c,r,panels,month,ref)
                c.execute(f"""INSERT INTO monthly SELECT security_id,report_period,kind,x.role,x.term,x.part::DATE,
                    min(signal_day),max(signal_day),count(*),count_if(price_volume_valid) FROM scored
                    CROSS JOIN LATERAL (VALUES {slots_sql()}) x(role,term,part,needed)
                    WHERE timely AND x.needed GROUP BY 1,2,3,4,5,6""")
            queue=out/'queue.parquet'
            save(c,"""SELECT security_id,report_period,kind,role,term,part,min(lo) lo,max(hi) hi,sum(n)::BIGINT n,
                sum(eligible)::BIGINT eligible FROM monthly GROUP BY ALL ORDER BY 1,2,4""",queue)
            counts=c.execute("""SELECT count(DISTINCT(security_id,part)),count(DISTINCT(security_id,part,term)),
                count(DISTINCT security_id) FROM monthly""").fetchone()
            return {'queue':queue},dict(report_keys=counts[0],field_keys=counts[1],issuers=counts[2],months=len(panel['months']))
    with exclusive_file_lock(settings.state/(NAME+'-queue.lock')):
        checkpoint(settings,r,path,deps,produce)
    return file_reference(settings,path/'manifest.json')
