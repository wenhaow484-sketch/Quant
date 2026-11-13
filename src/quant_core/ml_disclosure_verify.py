"""Read-only all-month acceptance and publishable aggregates for V8."""
from collections import Counter
import csv
from io import StringIO
import json
from pathlib import Path

import duckdb

from .csmar_financial import read
from .lake import sha256
from .ml_coverage_panel import GROUPS
from .ml_disclosure_queue import CONNECT, NAME, PROJECT_ROOT, TARGETS, TERMS, V7, bind_ref
from .ml_finance_panel import FEATURE_NAMES
from .published_experiments import PublicationReader
from .style_panel import KEY


def require_zero(c, query, description):
    n=c.execute(query).fetchall()[0][0]
    if n:
        raise ValueError(f'{description}: {n}')


def verify(settings,pins):
    r=PublicationReader(settings)
    v7=r.json(pins['v7']);panel=r.json(pins['panel']);ev=r.json(pins['evidence'])
    if pins['v7']!=read(V7)['panel'] or (panel['dependencies']['evidence'],panel['dependencies']['v7'])!=(pins['evidence'],pins['v7']):
        raise ValueError('Release baseline mismatch')
    if sorted(panel['months'])!=sorted(v7['months']) or len(panel['months'])!=70:
        raise ValueError('Incomplete frozen window')
    coverage=Counter();missing=Counter();routes=Counter();applied=Counter();rows=[]
    with duckdb.connect(config=CONNECT) as c:
        bind_ref(c,r,'proof',ev['outputs']['proofs'])
        require_zero(c,"""SELECT count(*) FROM (SELECT *,lead(pub) OVER(PARTITION BY security_id,part,term ORDER BY pub) following
            FROM proof) WHERE NOT isfinite(amt) OR pub<part OR last_signal_day<=pub OR
            (following IS NOT NULL AND (last_signal_day IS NULL OR following<last_signal_day)) OR nullif(witness,'') IS NULL""",'Ambiguous or undated proof')
        for m in sorted(panel['months']):
            old=r.json(v7['months'][m]);new=r.json(panel['months'][m])
            if new['dependencies']['previous']!=v7['months'][m]:
                raise ValueError('Wrong predecessor '+m)
            for version,data in [('a',new),('b',old)]:
                for name in ('model_features','parent_amounts','financial_inputs','ttm_fallbacks'):
                    c.read_parquet(str(r.file(data['outputs'][name])),file_row_number=True).create_view(version+name,replace=True)
            for name in ('delta','component_use','reasons'):
                bind_ref(c,r,name,new['outputs'][name])
            pop=c.execute("SELECT count(*),count(DISTINCT(security_id,trade_date)),count_if(price_volume_valid) FROM amodel_features").fetchall()[0]
            if pop!=(old['statistics']['rows'],old['statistics']['rows'],old['statistics']['price_volume']):
                raise ValueError('Stock pool mismatch '+m)
            for name in ('model_features','financial_inputs','parent_amounts','ttm_fallbacks'):
                require_zero(c,f"""SELECT count(*) FROM a{name} a FULL JOIN b{name} b USING(file_row_number)
                    WHERE (a.security_id,a.stock_code,a.trade_date) IS DISTINCT FROM (b.security_id,b.stock_code,b.trade_date)
                    OR a.security_id IS NULL OR b.security_id IS NULL""",'Candidate identity/order '+name)
            prior=' OR '.join(f'(b.{col} IS NOT NULL AND a.{col} IS DISTINCT FROM b.{col})'
                              for col in [*FEATURE_NAMES.values(),'loss_flag','price_volume_valid'])
            require_zero(c,'SELECT count(*) FROM amodel_features a JOIN bmodel_features b USING(file_row_number) WHERE '+prior,'Changed existing factor')
            require_zero(c,"""SELECT count(*) FROM component_use u LEFT JOIN proof p USING(security_id,part,term,pub,route)
                LEFT JOIN delta d USING(ord) WHERE p.amt IS DISTINCT FROM u.amt OR p.witness IS DISTINCT FROM u.witness
                OR p.version_id IS DISTINCT FROM u.version_id OR d.security_id IS DISTINCT FROM u.security_id
                OR u.trade_date::DATE<>d.signal_day OR u.pub>=d.signal_day OR p.last_signal_day<d.signal_day
                OR u.first_disclosure>=d.signal_day OR NOT (d.signal_day-d.report_period BETWEEN 0 AND 250)""",'Point-in-time evidence')
            checks={'ep':'d.parent_final/nullif(d.cap,0)',
                    'parent_roe_ttm':'CASE WHEN d.equity>0 AND d.equity_py>0 THEN d.parent_final/((d.equity+d.equity_py)/2) END',
                    'roa_ttm':'CASE WHEN d.assets>0 AND d.assets_py>0 THEN d.net_final/((d.assets+d.assets_py)/2) END',
                    'leverage':'d.liabilities/nullif(d.assets,0)','cash_profit':'d.ocf/nullif(abs(d.cash_net),0)'}
            for key,expr in checks.items():
                col=FEATURE_NAMES[key]
                require_zero(c,f"""SELECT count(*) FROM amodel_features a JOIN bmodel_features b USING(file_row_number)
                    LEFT JOIN delta d ON d.ord=a.file_row_number WHERE a.{col} IS NOT NULL AND b.{col} IS NULL AND
                    (d.security_id IS NULL OR ({expr}) IS NULL OR abs(a.{col}-({expr}))>1e-11 OR NOT isfinite(a.{col}))""",
                    'Recovered formula '+key)
            for col,role in [('parent_profit_ttm_cny','parent'),('consolidated_profit_ttm_cny','net')]:
                require_zero(c,f"""SELECT count(*) FROM afinancial_inputs a JOIN bfinancial_inputs b USING(file_row_number)
                    LEFT JOIN delta d ON d.ord=a.file_row_number WHERE a.{col} IS NOT NULL AND b.{col} IS NULL AND
                    (d.ord IS NULL OR a.{col} IS DISTINCT FROM CASE WHEN month(d.report_period)=12 THEN d.{role}0
                       ELSE d.{role}0+d.{role}_fy-d.{role}4 END)""",'Annual or interim TTM '+col)
            require_zero(c,"""SELECT count(*) FROM aparent_amounts p JOIN afinancial_inputs f USING(file_row_number)
                WHERE p.parent_profit_ttm_cny IS DISTINCT FROM f.parent_profit_ttm_cny""",'Shared parent TTM')
            for key in TARGETS:
                col=FEATURE_NAMES[key]
                require_zero(c,f"""SELECT count(*) FROM amodel_features f JOIN attm_fallbacks a USING(file_row_number)
                    JOIN bttm_fallbacks b USING(file_row_number) WHERE (f.{col} IS NOT NULL AND
                    (f.{col} IS DISTINCT FROM a.{key}_with_fallback OR a.{key}_back_value IS NOT NULL))
                    OR (f.{col} IS NULL AND a.{key}_back_value IS DISTINCT FROM b.{key}_back_value)""",'Fallback isolation')
            for pool,predicate in [('all','true'),('price_volume','a.price_volume_valid')]:
                terms=[]
                for ids in GROUPS.values():
                    terms.extend('count_if('+' AND '.join(f'isfinite({alias}.{FEATURE_NAMES[k]})' for k in ids)+')' for alias in ('b','a'))
                counts=c.execute(f"SELECT count(*),{','.join(terms)} FROM amodel_features a JOIN bmodel_features b USING(file_row_number) WHERE {predicate}").fetchall()[0]
                reported={x['factor']:x for x in new['statistics']['coverage'] if x['pool']==pool}
                for i,f in enumerate(GROUPS):
                    before,after=[v or 0 for v in counts[1+2*i:3+2*i]]
                    if (before,after,counts[0])!=(reported[f]['before'],reported[f]['after'],reported[f]['denominator']):
                        raise ValueError('Published coverage mismatch '+m+f)
                    rows.append(dict(month=m,**reported[f]))
                    for name,n in [('before',before),('after',after),('denominator',counts[0])]:
                        coverage[pool,f,name]+=n
            for f,w,n,eligible in c.sql('SELECT factor,why,n,eligible FROM reasons').fetchall():
                missing['all',f,w]+=n
                missing['price_volume',f,w]+=eligible or 0
            for route,term,n in c.sql('SELECT route,term,count(*) FROM component_use GROUP BY 1,2').fetchall():
                routes[route,term]+=n
            trace=c.sql("""SELECT count(*),count_if(price_volume_valid) FROM delta d
                JOIN amodel_features f ON d.ord=f.file_row_number""").fetchall()[0]
            applied['all']+=trace[0];applied['price_volume']+=trace[1] or 0
    metrics=[]
    for pool in ('all','price_volume'):
        for f in GROUPS:
            before,after,total=[coverage[pool,f,k] for k in ('before','after','denominator')]
            if f in FEATURE_NAMES and sum(n for (p,k,_),n in missing.items() if (p,k)==(pool,f))!=total-after:
                raise ValueError('Remaining reasons do not sum to missing rows '+f)
            metrics.append(dict(pool=pool,factor=f,before=before,after=after,added=after-before,exited=0,
                                denominator=total,coverage_pct=round(100*after/total,5)))
    return dict(version=NAME,v7_sha256=pins['v7']['sha256'],panel_sha256=pins['panel']['sha256'],coverage=metrics,
                missing=[dict(pool=p,factor=f,reason=w,n=n) for (p,f,w),n in sorted(missing.items()) if n],
                component_uses=[dict(route=k,term=t,n=n) for (k,t),n in sorted(routes.items())],
                rows_with_new_components=dict(applied)),rows


def export(summary,rows):
    docs=PROJECT_ROOT/'docs'
    csv_text=StringIO(newline='')
    writer=csv.DictWriter(csv_text,fieldnames=list(rows[0]),lineterminator='\n')
    writer.writeheader();writer.writerows(rows)
    for name,body in [('ml_disclosure_v8_summary.json',json.dumps(summary,ensure_ascii=False,indent=2)+'\n'),
                      ('ml_disclosure_v8_monthly.csv',csv_text.getvalue())]:
        p=docs/name
        if p.exists() and p.read_text(encoding='utf-8')!=body:
            raise ValueError('Public aggregate already exists with different content '+name)
        if not p.exists():
            with p.open('x',encoding='utf-8',newline='') as f:
                f.write(body)
