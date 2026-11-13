"""Build the V9 work list from every actual V8 missing security-day, without reading labels."""
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import json_new,sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_coverage_queue import ROLES, SLOTS, PERIODS
from .ml_disclosure_queue import RELEASE as V8, V7, ROLES8, CONNECT, bind_ref, shared, month_state
from .ml_finance_panel import FEATURE_NAMES
from .published_experiments import PublicationReader
from .style_panel import KEY,save

NAME='ml_complete_v9'
RELEASE=PROJECT_ROOT/'config/ml_complete_release_v9.json'
BITS={factor:1<<i for i,factor in enumerate(FEATURE_NAMES)}


def mask_sql(alias):
    return '+'.join(f'CASE WHEN isfinite({alias}.{col}) THEN 0 ELSE {BITS[f]} END'
                    for f,col in FEATURE_NAMES.items())


def issues_sql():
    records=[]
    for factor,bit in BITS.items():
        items=[]
        if factor in ('size','bp','ep'):
            items.append(('market_cap','signal_day','cap IS NULL'))
        if factor!='size':
            items.append(('main_disclosure','signal_day','NOT timely'))
        for role in SLOTS[factor]:
            term,offset=ROLES[role]
            value='cash_net' if factor=='cash_profit' and role=='net0' else role
            condition=f'timely AND {value} IS NULL'
            if role.startswith(('parent0','net0','parent_fy','net_fy','parent4','net4')) and factor!='cash_profit':
                name='parent_final' if role.startswith('parent') else 'net_final'
                condition+=f' AND {name} IS NULL'
                if offset!='cur':
                    condition+=' AND month(report_period)<>12'
            items.append((term,PERIODS[offset],condition))
        # If all amounts exist but the historical scope is unresolved, retain a report-level review.
        items.append(('version_or_scope','report_period','timely'))
        records.extend(f"('{factor}',{bit},'{term}',({part})::DATE,({when}))" for term,part,when in items)
    return ','.join(records)


def prepare_month(c,r,panels,month,previous,ref,out):
    month_state(c,r,panels,month,previous)
    c.fetchall()
    v8=r.json(ref)
    o=v8['outputs']
    bind_ref(c,r,'features8',o['model_features'])
    bind_ref(c,r,'d8',o['delta'])
    vals=','.join(f'f.{col} AS {k}' for k,col in FEATURE_NAMES.items())
    money=','.join(f'coalesce(d.{k},s.{k}) AS {k}' for k in (*ROLES8,'cash_net','parent_final','net_final'))
    carry='s.ord,s.security_id,s.stock_code,s.trade_date,s.signal_day,s.price_volume_valid,s.report_period,s.first_disclosure,s.report_age_days,s.kind,s.h0_tick,s.read_current,s.timely,s.general,s.parent_block,s.equity_block,s.raw_cap,s.cap,s.book,s.income,s.income_py,s.liabilities,s.ocf'
    c.execute(f"""CREATE OR REPLACE TEMP TABLE gap AS SELECT {carry},{money},{vals},{mask_sql('f')} AS mask,
        coalesce(m.decision,'report_clock_or_identity') AS clock_reason FROM scored s JOIN features8 f USING({KEY})
        LEFT JOIN d8 d ON (d.ord,d.security_id,d.stock_code,d.trade_date)=(s.ord,s.security_id,s.stock_code,s.trade_date)
        LEFT JOIN clocks m ON (m.security_id,m.stock_code,m.signal_day)=(s.security_id,s.stock_code,s.signal_day)
        WHERE ({mask_sql('f')})>0""")
    paths={name:out/(name+'.parquet') for name in ('context','needs')}
    save(c,'FROM gap ORDER BY ord',paths['context'])
    save(c,f"""WITH a AS (SELECT g.ord,g.security_id,g.stock_code,g.kind,g.report_period,g.first_disclosure,
        g.signal_day,g.price_volume_valid,g.mask,v.factor,v.bit,v.term,v.part FROM gap g
        CROSS JOIN LATERAL (VALUES {issues_sql()}) v(factor,bit,term,part,needed)
        WHERE (g.mask & v.bit)<>0 AND v.needed),
        b AS (SELECT *, count_if(term<>'version_or_scope') OVER(PARTITION BY ord,factor) other FROM a)
        SELECT security_id,stock_code,kind,report_period,first_disclosure,term,part,factor,mask,
        min(signal_day) lo,max(signal_day) hi,count(*) n,count_if(price_volume_valid) eligible
        FROM b WHERE term<>'version_or_scope' OR other=0 GROUP BY ALL ORDER BY 1,4,6,7,8,9""",paths['needs'])
    n,e=c.execute('SELECT count(*),count_if(price_volume_valid) FROM gap').fetchall()[0]
    return paths,dict(n=n,eligible=e or 0)


def plan(settings):
    r=PublicationReader(settings)
    pins8=read(V8);pins7=read(V7)
    old=r.json(pins8['panel']);prior=r.json(pins7['panel'])
    deps=dict(baseline=pins8['panel'],v7=pins7['panel'],engine=sha256(Path(__file__)),
              replay=sha256(Path(__file__).with_name('ml_disclosure_queue.py')))
    root=settings.reports/NAME/'queue'/fingerprint(deps)
    months={}
    with exclusive_file_lock(settings.state/(NAME+'-queue.lock')),duckdb.connect(config=CONNECT) as c:
        panels=shared(c,r,pins7)
        for m,ref in sorted(old['months'].items()):
            dest=root/m
            checkpoint(settings,r,dest,dict(run=fingerprint(deps),v8=ref,month=m),
                       lambda out:prepare_month(c,r,panels,m,prior['months'][m],ref,out))
            months[m]=file_reference(settings,dest/'manifest.json')
        def collect(out):
            paths={k:out/(k+'.parquet') for k in ('needs','masks')}
            parts=[r.json(ref) for ref in months.values()]
            for table in ('context','needs'):
                c.read_parquet([str(r.file(u['outputs'][table])) for u in parts]).create_view(table,replace=True)
            save(c,"""SELECT security_id,stock_code,kind,report_period,first_disclosure,term,part,factor,mask,
                min(lo) lo,max(hi) hi,sum(n)::BIGINT n,sum(eligible)::BIGINT eligible FROM needs GROUP BY ALL
                ORDER BY security_id,report_period,part,term,factor,mask""",paths['needs'])
            save(c,'SELECT mask,count(*) n,count_if(price_volume_valid)::BIGINT eligible FROM context GROUP BY 1 ORDER BY 1',paths['masks'])
            n,e,unique=c.execute('SELECT count(*),count_if(price_volume_valid),count(DISTINCT(security_id,trade_date)) FROM context').fetchall()[0]
            if unique!=n or e!=1131033 or n!=6939945-5666650:
                raise ValueError('V8 frozen gap population changed')
            return paths,dict(gap_rows=n,eligible_missing=e,months=70)
        result=checkpoint(settings,r,root/'combined',dict(**deps,months=months),collect)
    return file_reference(settings,root/'combined'/'manifest.json')
