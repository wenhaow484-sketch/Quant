"""Publish a separate current-period V8 panel on all original V7 security-days."""
from collections import Counter
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import json_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_coverage_panel import GROUPS, reason
from .ml_disclosure_queue import (CONNECT, NAME, ROLES8, TARGETS, V4, V6, V7,
                                  bind_ref, month_state, shared, slots_sql)
from .ml_finance_panel import FEATURE_NAMES, ratio
from .ml_finance_periods import ttm_sql
from .published_experiments import PublicationReader
from .style_panel import KEY, save


def use_fields(c):
    c.execute(f"""CREATE OR REPLACE TEMP TABLE used8 AS SELECT s.ord,s.security_id,s.stock_code,s.trade_date,
        s.report_period,s.first_disclosure,s.h0_tick,v.role,p.part,p.term,p.amt,p.pub,p.last_signal_day,
        p.route,p.witness,p.version_id FROM scored s
        CROSS JOIN LATERAL (VALUES {slots_sql()}) v(role,term,part,needed)
        JOIN pr8 p ON p.security_id=s.security_id AND p.term=v.term AND p.part=v.part::DATE
         AND p.pub<s.signal_day AND (p.last_signal_day IS NULL OR s.signal_day<=p.last_signal_day)
        JOIN pieces k ON (k.security_id,k.period,k.tick,k.role,k.part)=(s.security_id,s.report_period,s.h0_tick,v.role,p.part)
         AND k.compatible AND (k.amount IS NULL OR k.amount=p.amt)
         AND (k.route IS DISTINCT FROM 'same_day_amount_conflict' OR p.pub>=k.starts)
         AND (k.route IS DISTINCT FROM 'version_expired' OR p.pub+1>=k.starts)
        WHERE v.needed AND s.general AND s.read_current AND (v.role<>'net0' OR s.cash_net IS NULL OR abs(s.cash_net-p.amt)<0.005)
        AND NOT EXISTS (SELECT 1 FROM scope_guards g WHERE g.security_id=s.security_id AND s.signal_day>g.pub
           AND g.period IN (s.report_period,p.part) AND (g.wide OR p.term='parent_profit'))""")
    if c.execute('SELECT count(*)-count(DISTINCT(ord,role)) FROM used8').fetchone()[0]:
        raise ValueError('Overlapping intervals at consumption')
    fields=','.join(f"max(amt) FILTER(WHERE role='{role}')::DOUBLE AS {role}" for role in ROLES8)
    replacement=','.join(f'coalesce(s.{role},u.{role}) AS {role}' for role in ROLES8)
    c.execute(f"""CREATE OR REPLACE TEMP VIEW supplemented AS WITH u AS
        (SELECT ord,{fields} FROM used8 GROUP BY 1) SELECT s.* REPLACE ({replacement},
        coalesce(s.cash_net,u.net0) AS cash_net),u.ord IS NOT NULL AS used_new FROM scored s LEFT JOIN u USING(ord)""")
    formulas=[ttm_sql(prefix)[0].replace('month(period)','month(report_period)') for prefix in ('parent','net')]
    c.execute(f"""CREATE OR REPLACE TEMP TABLE v8 AS WITH a AS (SELECT * EXCLUDE(parent_final,net_final),
        coalesce(parent_final,CASE WHEN used_new AND NOT parent_block THEN {formulas[0]} END) parent_final,
        coalesce(net_final,CASE WHEN used_new THEN {formulas[1]} END) net_final FROM supplemented)
        SELECT * REPLACE (
        coalesce(ep,CASE WHEN used_new AND NOT parent_block AND cap>0 THEN parent_final/cap END) AS ep,
        coalesce(parent_roe_ttm,CASE WHEN used_new AND NOT parent_block AND NOT equity_block
          THEN {ratio('parent_final','equity','equity_py')} END) AS parent_roe_ttm,
        coalesce(roa_ttm,CASE WHEN used_new THEN {ratio('net_final','assets','assets_py')} END) AS roa_ttm,
        coalesce(cash_profit,CASE WHEN used_new THEN ocf/nullif(abs(cash_net),0) END) AS cash_profit,
        coalesce(leverage,CASE WHEN used_new AND assets>0 AND liabilities>=0 THEN liabilities/assets END) AS leverage)
        FROM a""")


def adjusted_fallback(c,out):
    columns=[]
    for term in TARGETS:
        for col in c.table('fallback').columns:
            if col==term+'_with_fallback':
                columns.append(f'coalesce(s.{term},b.{term}_back_value) AS {col}')
            elif col.startswith(term+'_'):
                columns.append(f'CASE WHEN s.{term} IS NULL THEN b.{col} END AS {col}')
    save(c,f"SELECT b.* REPLACE ({','.join(columns)}) FROM fallback b JOIN v8 s USING({KEY}) ORDER BY s.ord",out)


def monthly(c,r,panels,m,ref,folder):
    prev=month_state(c,r,panels,m,ref)
    outputs=prev['outputs']
    use_fields(c)
    for tbl,col in [('parent7','parent_amounts'),('fin7','financial_inputs'),('fallback','ttm_fallbacks')]:
        bind_ref(c,r,tbl,outputs[col])
    paths={k:folder/(k+'.parquet') for k in ('model_features','parent_amounts','financial_inputs','ttm_fallbacks',
                                             'component_use','delta','reasons')}
    cols=','.join(f's.{f} AS {v}' for f,v in FEATURE_NAMES.items())
    save(c,f"""SELECT f.* REPLACE ({cols},coalesce(f.loss_flag,CASE WHEN s.used_new AND s.cash_net IS NOT NULL
        THEN s.cash_net<0 END) AS loss_flag) FROM v7_features f JOIN v8 s USING({KEY}) ORDER BY ord""",paths['model_features'])
    save(c,f"""SELECT p.* REPLACE (s.parent_final AS parent_profit_ttm_cny,
        CASE WHEN p.parent_profit_ttm_cny IS NULL AND s.parent_final IS NOT NULL THEN 'v8_dated_components' ELSE p.source END AS source,
        (p.recovered_numerator OR (p.parent_profit_ttm_cny IS NULL AND s.parent_final IS NOT NULL)) AS recovered_numerator)
        FROM parent7 p JOIN v8 s USING({KEY}) ORDER BY ord""",paths['parent_amounts'])
    amounts={'parent_final':'parent_profit_ttm_cny','net_final':'consolidated_profit_ttm_cny','cash_net':'consolidated_profit_ytd_cny',
            'equity':'parent_equity_end_cny','equity_py':'parent_equity_prior_end_cny','assets':'assets_end_cny','assets_py':'assets_prior_end_cny'}
    cols=','.join(f'coalesce(f.{col},CASE WHEN s.used_new THEN s.{role} END) AS {col}' for role,col in amounts.items())
    save(c,f"SELECT f.* REPLACE ({cols}) FROM fin7 f JOIN v8 s USING({KEY}) ORDER BY s.ord",paths['financial_inputs'])
    adjusted_fallback(c,paths['ttm_fallbacks'])
    save(c,'SELECT * FROM used8 ORDER BY ord,role',paths['component_use'])
    save(c,f"""SELECT s.ord,{','.join('s.'+x for x in KEY.split(','))},s.report_period,s.signal_day,s.first_disclosure,
        s.cap,s.parent_final,s.net_final,s.parent0,s.parent4,s.parent_fy,s.net0,s.net4,s.net_fy,
        s.equity,s.equity_py,s.assets,s.assets_py,s.cash_net,s.ocf,s.liabilities
        FROM v8 s WHERE used_new ORDER BY ord""",paths['delta'])
    reasons=','.join(f"('{f}',s.{f} IS NULL,{reason(f)})" for f in FEATURE_NAMES)
    save(c,f"""SELECT x.factor,x.why,count(*) n,count_if(s.price_volume_valid) eligible FROM v8 s
        LEFT JOIN clocks m ON (m.security_id,m.stock_code,m.signal_day)=(s.security_id,s.stock_code,s.signal_day)
        CROSS JOIN LATERAL (VALUES {reasons}) x(factor,missing,why) WHERE x.missing GROUP BY ALL ORDER BY ALL""",paths['reasons'])
    current=c.read_parquet(str(paths['model_features']),file_row_number=True)
    current.create_view('reading8',replace=True)
    c.read_parquet(str(r.file(outputs['model_features'])),file_row_number=True).create_view('reading7',replace=True)
    check=','.join(f"count_if(b.{col} IS NOT NULL AND a.{col} IS DISTINCT FROM b.{col})"
                   for col in [*FEATURE_NAMES.values(),'loss_flag'])
    tally=c.execute(f"""SELECT count(*),count(DISTINCT (a.security_id,a.trade_date)),count_if(
        (a.security_id,a.stock_code,a.trade_date,a.price_volume_valid) IS DISTINCT FROM
        (b.security_id,b.stock_code,b.trade_date,b.price_volume_valid)),{check}
        FROM reading8 a FULL JOIN reading7 b USING(file_row_number)""").fetchone()
    if tally[:2]!=(prev['statistics']['rows'],)*2 or any(tally[2:]):
        raise ValueError('Prior values or population changed '+m)
    coverage=[]
    for pool,cond in [('all','true'),('price_volume','a.price_volume_valid')]:
        expr=[]
        for names in GROUPS.values():
            cols=[FEATURE_NAMES[f] for f in names]
            expr.extend('count_if('+' AND '.join(f'isfinite({alias}.{col})' for col in cols)+')' for alias in ('b','a'))
        vals=c.execute(f"SELECT count(*),{','.join(expr)} FROM reading7 b JOIN reading8 a USING(file_row_number) WHERE {cond}").fetchall()[0]
        for i,key in enumerate(GROUPS):
            before,after=[v or 0 for v in vals[1+i*2:3+i*2]]
            coverage.append(dict(pool=pool,factor=key,denominator=vals[0],before=before,after=after,added=after-before,exited=0))
    return paths,dict(rows=tally[0],price_volume=prev['statistics']['price_volume'],coverage=coverage)


def build(settings,pins):
    r=PublicationReader(settings)
    pins7=read(V7)
    if pins['v7']!=pins7['panel']:
        raise ValueError('V7 baseline mismatch')
    base=r.json(pins7['panel'])
    evidence=r.json(pins['evidence'])
    if any(evidence['dependencies'].get(k)!=pins[k] for k in ('plan','directory','filings','cells') if k in pins):
        raise ValueError('Evidence belongs to different input versions')
    deps=dict(v7=pins['v7'],plan=pins['plan'],evidence=pins['evidence'],engine=sha256(Path(__file__)),
              replay=sha256(Path(__file__).with_name('ml_coverage_panel.py')),queue=sha256(Path(__file__).with_name('ml_disclosure_queue.py')))
    if deps['replay']!=base['dependencies']['engine']:
        raise ValueError('V7 formulas have changed')
    root=settings.mart/NAME/'panel'/fingerprint(deps)
    with exclusive_file_lock(settings.state/(NAME+'-panel.lock')), duckdb.connect(config=CONNECT) as c:
        panels=shared(c,r,pins7)
        bind_ref(c,r,'pr8',evidence['outputs']['proofs'])
        bind_ref(c,r,'pieces',r.json(read(V4)['periods'])['outputs']['components'])
        versions=r.json(read(V6)['versions'])['outputs']
        bind_ref(c,r,'cmp',versions['comparison_guards'])
        bind_ref(c,r,'review',versions['assessment'])
        c.execute("""CREATE TEMP TABLE scope_guards AS SELECT security_id,part period,pub,scope_change wide FROM cmp
            UNION SELECT security_id,review_period,pub,scope_change FROM cmp
            UNION SELECT security_id,part,first_day,true FROM review WHERE initial_decision='two_accounting_bases'""")
        months={}
        for m,ref in sorted(base['months'].items()):
            folder=root/m
            checkpoint(settings,r,folder,dict(run=fingerprint(deps),month=m,previous=ref),
                       lambda out:monthly(c,r,panels,m,ref,out))
            months[m]=file_reference(settings,folder/'manifest.json')
        path=root/'manifest.json'
        body=dict(kind=NAME,dependencies=deps,months=months)
        if not path.exists():
            json_new(path,body)
        if read(path)!=body:
            raise ValueError('Inconsistent V8 release manifest')
    return file_reference(settings,path)
