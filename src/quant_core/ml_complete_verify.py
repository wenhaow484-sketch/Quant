"""Recompute all release metrics independently from V9 partitions and audit the dated ingredients."""
from collections import Counter
import csv
from io import StringIO
import json
from math import ceil

import duckdb

from .ml_complete_queue import NAME, CONNECT, PROJECT_ROOT, bind_ref, read
from .ml_coverage_panel import GROUPS
from .ml_disclosure_queue import RELEASE as V8
from .ml_disclosure_verify import require_zero
from .ml_finance_panel import FEATURE_NAMES
from .ml_complete_repair_projection import AMOUNTS,P_AND_L,FORMULAS
from .published_experiments import PublicationReader

CHECKS={
    'size':'ln(nullif(d.cap,0))',
    'bp':'d.book/nullif(d.cap,0)',
    'ep':'d.parent_final/nullif(d.cap,0)',
    'parent_roe_ttm':'CASE WHEN d.equity>0 AND d.equity_py>0 THEN 2*d.parent_final/(d.equity+d.equity_py) END',
    'roa_ttm':'CASE WHEN d.assets>0 AND d.assets_py>0 THEN 2*d.net_final/(d.assets+d.assets_py) END',
    'revenue_yoy':'(d.income-d.income_py)/nullif(abs(d.income_py),0)',
    'cash_profit':'d.ocf/nullif(abs(d.cash_net),0)',
    'leverage':'CASE WHEN d.assets>0 AND d.liabilities>=0 THEN d.liabilities/d.assets END',
}
POOLS={'all':6939945,'price_volume':6566854}


def coverage_projection():
    return ','.join('count_if('+' AND '.join(f'isfinite({a}.{FEATURE_NAMES[k]})' for k in members)+')'
                    for members in GROUPS.values() for a in ('b','a'))


def verify(settings,pins,*,local=False):
    r=PublicationReader(settings)
    base=r.json(pins['baseline'])
    pref=pins['local_panel' if local else 'panel']
    panel=r.json(pref)
    ev=pins['local' if local else 'evidence']
    if (pins['baseline']!=read(V8)['panel'] or panel['dependencies']['baseline']!=pins['baseline'] or
            panel['dependencies']['evidence']!=ev or sorted(base['months'])!=sorted(panel['months']) or len(panel['months'])!=70):
        raise ValueError('V9 release dependency mismatch')
    if panel['dependencies']['stage']!=('local_audit' if local else 'complete'):
        raise ValueError('Wrong publication stage')
    totals,reasons,remains,uses,days100=Counter(),Counter(),Counter(),Counter(),Counter()
    rows=[];examples={}
    classifications=Counter()
    old_differences=Counter(); intersections=Counter()
    with duckdb.connect(config=CONNECT) as c:
        bind_ref(c,r,'proof',r.json(ev)['outputs']['proofs'])
        bind_ref(c,r,'market',r.json(pins['market'])['outputs']['market'])
        require_zero(c,"""SELECT count(*) FROM (SELECT *,lead(pub) OVER(PARTITION BY sid,part,term,template ORDER BY pub) AS next_publication
            FROM proof) WHERE NOT isfinite(amt) OR pub<carrier OR carrier<part OR nullif(witness,'') IS NULL
            OR last_day<=pub OR next_publication IS NOT NULL AND (last_day IS NULL OR last_day>next_publication)""",'Proof intervals')
        require_zero(c,"""SELECT count(*) FROM market WHERE decision='verified_direct_cap_alias' AND
            (capital IS NULL OR capital<=0 OR NOT isfinite(capital) OR length(identity_sha)<>64 OR length(receipt)<>64)""",'Direct capitalization')
        for month,mref in sorted(panel['months'].items()):
            previous=r.json(base['months'][month]); new=r.json(mref)
            if new['dependencies']['previous']!=base['months'][month]:
                raise ValueError('Wrong month predecessor '+month)
            for short,src in [('a',new),('b',previous)]:
                for name in ('model_features','parent_amounts','financial_inputs','ttm_fallbacks'):
                    c.read_parquet(str(r.file(src['outputs'][name])),file_row_number=True).create_view(short+name,replace=True)
            for name in ('component_use','gap_decisions','amount_delta'):
                bind_ref(c,r,name,new['outputs'][name])
            repaired='feature_changes' in new['outputs']
            if repaired:
                for key in ('fixes','feature_changes','repair_amounts'):
                    bind_ref(c,r,key,new['outputs'][key])
                stage=r.json(new['dependencies']['stage'])
                c.read_parquet(str(r.file(stage['outputs']['model_features'])),file_row_number=True).create_view('pre_repair',replace=True)
            bind_ref(c,r,'baseline_context',r.json(new['dependencies']['queue'])['outputs']['context'])
            a='amodel_features';b='bmodel_features'
            for name in ('model_features','parent_amounts','financial_inputs','ttm_fallbacks'):
                require_zero(c,f"""SELECT count(*) FROM a{name} a FULL JOIN b{name} b USING(file_row_number)
                    WHERE a.security_id IS NULL OR b.security_id IS NULL OR (a.security_id,a.stock_code,a.trade_date)
                    IS DISTINCT FROM (b.security_id,b.stock_code,b.trade_date)""",'Key/order '+month+'/'+name)
            if c.execute(f'SELECT count(*)-count(DISTINCT(security_id,trade_date)) FROM {a}').fetchone()[0]:
                raise ValueError('Duplicate candidate key '+month)
            old=' OR '.join(f'(b.{k} IS NOT NULL AND a.{k} IS DISTINCT FROM b.{k})'
                            for k in [*FEATURE_NAMES.values(),'price_volume_valid','loss_flag'])
            if repaired:
                require_zero(c,f'SELECT count(*) FROM pre_repair a JOIN {b} b USING(file_row_number) WHERE '+old,'Existing values before documented repairs')
                compare=','.join(f"('{key}',p.{v},a.{v})" for key,v in FEATURE_NAMES.items())
                require_zero(c,f"""WITH edges AS (SELECT a.file_row_number ord,x.* FROM {a} a JOIN pre_repair p USING(file_row_number)
                    CROSS JOIN LATERAL(VALUES {compare}) x(factor,old,new) WHERE x.old IS DISTINCT FROM x.new)
                    SELECT count(*) FROM edges e FULL JOIN feature_changes x USING(ord,factor) WHERE e.factor IS NULL OR x.factor IS NULL
                    OR (e.old,e.new) IS DISTINCT FROM (x.old,x.new)""",'Every changed old value must have a repair')
                require_zero(c,"""SELECT count(*) FROM feature_changes f WHERE NOT EXISTS(SELECT 1 FROM fixes x WHERE x.ord=f.ord
                    AND x.pub<x.trade_date::DATE AND x.cutoff>=x.trade_date::DATE AND nullif(x.witness,'') IS NOT NULL)""",'Undated repair')
                require_zero(c,f"""SELECT count(*) FROM {a} a JOIN pre_repair p USING(file_row_number) WHERE
                    a.price_volume_valid IS DISTINCT FROM p.price_volume_valid OR (a.loss_flag IS DISTINCT FROM p.loss_flag AND
                    NOT EXISTS(SELECT 1 FROM fixes x WHERE x.ord=a.file_row_number AND x.role='net0'))""",'Unexpected loss status or eligibility')
                rcols=','.join(f'i.{v} AS {k}' for k,v in {**AMOUNTS,**P_AND_L}.items())
                c.execute(f'CREATE OR REPLACE TEMP VIEW repair_check_inputs AS SELECT i.file_row_number ord,i.vendor_positive_market_cap_cny cap,{rcols} FROM afinancial_inputs i')
                for k,expr in FORMULAS.items():
                    require_zero(c,f"""SELECT count(*) FROM feature_changes x JOIN repair_check_inputs m USING(ord)
                        WHERE x.factor='{k}' AND (isfinite(x.new) IS DISTINCT FROM isfinite(({expr}))
                        OR abs(x.new-({expr}))>1e-11*greatest(1,abs(x.new)))""",'Repaired formula '+k)
            else:
                require_zero(c,f'SELECT count(*) FROM {a} a JOIN {b} b USING(file_row_number) WHERE '+old,'Existing values')
            if not local:
                for term,route,unit,n in c.execute("""SELECT x.term,p.route,
                    CASE WHEN starts_with(p.route,'printed_') THEN split_part(p.witness,'|',2) ELSE '元' END AS unit,
                    count(*) FROM bfinancial_inputs f CROSS JOIN LATERAL (VALUES
                        ('assets',f.report_period,f.assets_end_cny),('assets',last_day(f.report_period-INTERVAL '1 year'),f.assets_prior_end_cny),
                        ('parent_equity',f.report_period,f.parent_equity_end_cny),
                        ('parent_equity',last_day(f.report_period-INTERVAL '1 year'),f.parent_equity_prior_end_cny),
                        ('profit',f.report_period,f.consolidated_profit_ytd_cny),('ordinary_book',f.report_period,f.ordinary_book_cny),
                        ('ocf',f.report_period,f.operating_cashflow_ytd_cny),('liabilities',f.report_period,f.liabilities_end_cny),
                        ('revenue',f.report_period,f.revenue_ytd_cny),
                        ('revenue',last_day(f.report_period-INTERVAL '1 year'),f.prior_revenue_ytd_cny)) x(term,part,amt)
                    JOIN proof p ON (p.sid,p.part,p.term,p.template)=(f.security_id,x.part,x.term,f.kind)
                      AND p.pub<f.trade_date::DATE AND (p.last_day IS NULL OR p.last_day>=f.trade_date::DATE)
                    WHERE f.first_disclosure<f.trade_date AND f.report_age_days BETWEEN 0 AND 250
                      AND x.amt IS NOT NULL AND abs(x.amt-p.amt::DOUBLE)>.011 GROUP BY 1,2,3""").fetchall():
                    old_differences[term,route,unit]+=n
            require_zero(c,"""SELECT count(*) FROM (SELECT ord,factor FROM gap_decisions GROUP BY 1,2 HAVING count(*)<>1)""",
                         'Repeated gap key')
            require_zero(c,"""SELECT count(*) FROM component_use u LEFT JOIN proof p ON
                (p.sid,p.part,p.term,p.template,p.pub,p.route,p.witness)=(u.security_id,u.part,u.term,u.template,u.pub,u.route,u.witness)
                WHERE p.amt IS DISTINCT FROM u.amt OR p.sid IS NULL OR u.pub>=u.signal_day OR p.last_day<u.signal_day
                  OR u.first_disclosure>=u.signal_day OR NOT(u.signal_day-u.report_period BETWEEN 0 AND 250)""",'Information clock')
            for key,formula in CHECKS.items():
                col=FEATURE_NAMES[key]
                require_zero(c,f"""SELECT count(*) FROM {a} a JOIN {b} b USING(file_row_number)
                    LEFT JOIN amount_delta d ON d.ord=a.file_row_number WHERE a.{col} IS NOT NULL AND b.{col} IS NULL AND
                    {("NOT EXISTS(SELECT 1 FROM feature_changes x WHERE x.ord=a.file_row_number AND x.factor='"+key+"') AND") if repaired else ''}
                    (d.security_id IS NULL OR ({formula}) IS NULL OR abs(a.{col}-({formula}))>1e-10*greatest(1,abs(a.{col}))
                    OR NOT isfinite(a.{col}))""",'Formula '+month+'/'+key)
                if key not in examples:
                    row=c.execute(f"""SELECT a.stock_code,strftime(a.trade_date,'%Y-%m-%d'),d.report_period,d.first_disclosure,
                        a.{col},coalesce(min(u.route),CASE WHEN count(d.cap_receipt)>0 THEN 'verified_direct_cap_alias'
                            ELSE 'dated_shared_inputs' END) FROM {a} a JOIN {b} b USING(file_row_number)
                        JOIN amount_delta d ON d.ord=a.file_row_number LEFT JOIN component_use u USING(ord)
                        WHERE b.{col} IS NULL AND a.{col} IS NOT NULL AND a.price_volume_valid GROUP BY ALL
                        ORDER BY a.trade_date,a.stock_code LIMIT 1""".replace('ORDER BY a.trade_date,a.stock_code','ORDER BY 2,1')).fetchone()
                    if row:
                        examples[key]=[str(v) if v is not None else None for v in row]
            require_zero(c,"""SELECT count(*) FROM aparent_amounts a JOIN afinancial_inputs f USING(file_row_number)
                WHERE a.parent_profit_ttm_cny IS DISTINCT FROM f.parent_profit_ttm_cny""",'Shared earnings')
            if not local:
                require_zero(c,"""SELECT count(*) FROM attm_fallbacks a JOIN afinancial_inputs f USING(file_row_number)
                    WHERE a.report_period IS DISTINCT FROM f.report_period""",'Current period on fallback view')
            for name,key in [('parent','parent_profit_ttm_cny'),('net','consolidated_profit_ttm_cny')]:
                require_zero(c,f"""SELECT count(*) FROM afinancial_inputs a JOIN bfinancial_inputs b USING(file_row_number)
                    LEFT JOIN amount_delta d ON d.ord=a.file_row_number
                    LEFT JOIN baseline_context g ON g.ord=a.file_row_number WHERE a.{key} IS NOT NULL AND b.{key} IS NULL
                    {("AND NOT EXISTS(SELECT 1 FROM repair_amounts x WHERE x.ord=a.file_row_number AND x.c_"+name+"_final)") if repaired else ''}
                    AND a.{key} IS DISTINCT FROM CASE WHEN g.timely AND g.report_period=a.report_period THEN g.{name}_final END
                    AND a.{key} IS DISTINCT FROM CASE WHEN month(d.report_period)=12 THEN d.{name}0
                        ELSE d.{name}0+d.{name}_fy-d.{name}4 END""",'TTM lineage or construction')
            for key in ('ep','parent_roe_ttm','roa_ttm'):
                col=FEATURE_NAMES[key]
                require_zero(c,f"""SELECT count(*) FROM amodel_features f JOIN attm_fallbacks a USING(file_row_number)
                    JOIN bttm_fallbacks b USING(file_row_number) WHERE (f.{col} IS NOT NULL AND
                    (f.{col} IS DISTINCT FROM a.{key}_with_fallback OR a.{key}_back_value IS NOT NULL))
                    OR (f.{col} IS NULL AND a.{key}_back_value IS DISTINCT FROM b.{key}_back_value)""",'Separate fallback')
            for pool,where in [('all','true'),('price_volume','a.price_volume_valid')]:
                for k,field in [('bp','ordinary_book_cny'),('ep','parent_profit_ttm_cny')]:
                    for cap,amount,n in c.execute(f"""SELECT coalesce(isfinite(vendor_positive_market_cap_cny) AND
                        vendor_positive_market_cap_cny>0,false),isfinite({field}) IS TRUE,count(*) FROM afinancial_inputs a
                        WHERE {where} GROUP BY 1,2""").fetchall():
                        intersections[pool,k,cap,amount]+=n
                counts=c.execute(f'SELECT count(*),{coverage_projection()} FROM {a} a JOIN {b} b USING(file_row_number) WHERE {where}').fetchone()
                published={z['factor']:z for z in new['statistics']['coverage'] if z['pool']==pool}
                for i,key in enumerate(GROUPS):
                    before,after=(n or 0 for n in counts[1+i*2:3+i*2])
                    old=published[key]
                    if (before,after,counts[0])!=(old['before'],old['after'],old['denominator']):
                        raise ValueError('Coverage discrepancy '+month+key)
                    rows.append(dict(month=month,**old))
                    rows[-1].update(coverage_before_pct=round(100*before/counts[0],6) if counts[0] else None,
                        coverage_after_pct=round(100*after/counts[0],6) if counts[0] else None,
                        delta_pp=round(100*(after-before)/counts[0],6) if counts[0] else None)
                    for label,z in [('before',before),('after',after),('denominator',counts[0]),('added',old['added']),
                                    ('exited',old.get('exited',0)),('corrected',old.get('corrected',0))]:
                        totals[pool,key,label]+=z
                conditions='' if pool=='all' else 'WHERE price_volume_valid'
                for k,rs,n in c.execute(f'SELECT factor,reason,count(*) FROM gap_decisions {conditions} GROUP BY 1,2').fetchall():
                    reasons[pool,k,rs]+=n
                # Each security-day contributes once to the common-coverage ceiling.
                for state,n in c.execute(f"""WITH by_day AS (SELECT ord,
                    bool_or(disposition='formula_undefined') bad_formula,bool_or(disposition='scope_incomparable') bad_scope,
                    bool_or(disposition='not_public') not_public,bool_or(disposition='external_source_blocked') AS remote_blocked,
                    bool_and(disposition='recovered') complete FROM gap_decisions {conditions} GROUP BY ord)
                    SELECT CASE WHEN complete THEN 'recovered' WHEN bad_formula THEN 'formula_undefined' WHEN bad_scope THEN 'scope_incomparable'
                     WHEN not_public THEN 'not_public' WHEN remote_blocked THEN 'external_source_blocked' ELSE 'evidence_unresolved' END,count(*)
                    FROM by_day GROUP BY 1""").fetchall():
                    remains[pool,state]+=n
            projections=','.join('count_if(price_volume_valid AND '+' AND '.join('isfinite('+FEATURE_NAMES[k]+')' for k in members)+')'
                                for members in GROUPS.values())
            for rec in c.execute('SELECT trade_date,'+projections+' FROM amodel_features GROUP BY 1').fetchall():
                for k,n in zip(GROUPS,rec[1:]):
                    days100[k]+=int((n or 0)>=100)
            for rt,term,n in c.execute('SELECT route,term,count(*) FROM component_use GROUP BY 1,2').fetchall():
                uses[rt,term]+=n
            if not local and pins.get('local_panel'):
                original_local=r.json(r.json(pins['local_panel'])['months'][month])
                c.read_parquet(str(r.file(original_local['outputs']['model_features'])),file_row_number=True).create_view('checked_local',replace=True)
                expr=[]
                for members in GROUPS.values():
                    btest=' AND '.join('coalesce(isfinite(b.'+FEATURE_NAMES[k]+'),false)' for k in members)
                    ltest=' AND '.join('coalesce(isfinite(l.'+FEATURE_NAMES[k]+'),false)' for k in members)
                    atest=' AND '.join('coalesce(isfinite(a.'+FEATURE_NAMES[k]+'),false)' for k in members)
                    expr.extend([f'count_if(({atest}) AND NOT ({btest}) AND ({ltest}))',
                                 f'count_if(({atest}) AND NOT ({btest}) AND NOT ({ltest}))'])
                for pool,where in [('all','true'),('price_volume','a.price_volume_valid')]:
                    vec=c.execute('SELECT '+','.join(expr)+f' FROM {a} a JOIN {b} b USING(file_row_number) '
                                  'JOIN checked_local l USING(file_row_number) WHERE '+where).fetchone()
                    for i,key in enumerate(GROUPS):
                        classifications[pool,key,'local_stage']+=vec[2*i] or 0
                        classifications[pool,key,'after_targeted_review']+=vec[2*i+1] or 0
    metrics=[];distances={}
    for pool,den in POOLS.items():
        def groups(k):
            return [totals[pool,k,x] for x in ('before','after','denominator')]
        for k in GROUPS:
            bef,aft,total=groups(k)
            if total!=den or (k in FEATURE_NAMES and den-aft!=sum(n for (p,f,w),n in reasons.items() if p==pool and f==k and w!='recovered')):
                raise ValueError('Unaccounted candidates '+k)
            metric=dict(pool=pool,factor=k,denominator=den,before=bef,after=aft,added=aft-bef,exited=0,net=aft-bef,
                coverage_pct=round(100*aft/den,5),delta_pp=round(100*(aft-bef)/den,5))
            if classifications:
                metric.update({phase:classifications[pool,k,phase] for phase in ('local_stage','after_targeted_review')})
                if metric['local_stage']+metric['after_targeted_review']!=totals[pool,k,'added']:
                    raise ValueError('Double-counted recovery stages')
            metric.update(added=totals[pool,k,'added'],exited=totals[pool,k,'exited'])
            if not local:
                metric['corrected']=totals[pool,k,'corrected']
            if metric['added']-metric['exited']!=metric['net']:
                raise ValueError('Recovery and exit counts do not reconcile')
            metrics.append(metric)
        b,a,den=groups('all_eight')
        if remains[pool,'recovered']!=totals[pool,'all_eight','added'] or sum(n for (p,k),n in remains.items() if p==pool and k!='recovered')!=den-a:
            raise ValueError('Unaccounted overlap')
        blocked=sum(remains[pool,k] for k in ('formula_undefined','scope_incomparable','not_public'))
        distances[pool]=dict(to_95=max(0,ceil(95*den/100)-a),to_99=max(0,ceil(99*den/100)-a),
            conditional_max=den-blocked,remaining_after_known_limits=den-blocked-a)
    summary=dict(version=NAME,stage=panel['dependencies']['stage'],months=70,baseline=pins['baseline']['sha256'],panel=pref['sha256'],
        coverage=metrics,at_least_100=dict(days100),thresholds=distances,
        common_remaining=[dict(pool=p,reason=w,days=n) for (p,w),n in sorted(remains.items())],
        missing=[dict(pool=p,factor=k,reason=w,days=n) for (p,k,w),n in sorted(reasons.items()) if w!='recovered' and n],
        component_uses=[dict(route=rt,term=t,uses=n) for (rt,t),n in sorted(uses.items())])
    if not local:
        receipt=r.json(pins['network_accounting'])
        if any(receipt['dependencies'][k]!=pins[k] for k in ('filings','directory','market','old_value_targets','market_acquisition')):
            raise ValueError('Request ledger does not belong to this release')
        r.file(receipt['outputs']['network_receipts'])
        summary['requests']={k:v for k,v in receipt['statistics'].items() if k!='seconds'}
        summary['official_directory']=r.json(pins['directory'])['statistics']
        summary['filings_review']=r.json(pins['filings'])['statistics']
        filings=r.json(pins['filings'])
        with duckdb.connect(config=CONNECT) as audit:
            bind_ref(audit,r,'docs',filings['outputs']['traces'])
            summary['official_document_outcomes']=[
                dict(status=status,documents=n,documents_with_file=hashed,fields_recorded=cells)
                for status,n,hashed,cells in audit.execute(
                    'SELECT status,count(*),count(sha),sum(cells) FROM docs GROUP BY status ORDER BY status').fetchall()]
            if sum(row['documents'] for row in summary['official_document_outcomes'])!=filings['statistics']['documents']:
                raise ValueError('Official document outcome counts differ')
        selected=r.json(pins['evidence'])
        with duckdb.connect(config=CONNECT) as audit:
            bind_ref(audit,r,'financial_fields',selected['outputs']['field_status'])
            summary['field_review']=dict(zip(('company_period_fields','no_candidate_amount','no_dated_evidence','with_dated_evidence'),
                audit.execute('SELECT count(*),count_if(observations=0),count_if(accepted_intervals=0),'
                    'count_if(accepted_intervals>0) FROM financial_fields').fetchone()))
            bind_ref(audit,r,'accepted_openings',selected['outputs']['opening_reconciliations'])
            summary['reconciled_opening_comparisons']=audit.execute('SELECT count(*) FROM accepted_openings').fetchone()[0]
        if pins.get('filing_campaign'):
            summary['original_filings_review']=r.json(pins['filing_campaign'])['statistics']
        if 'filings_base' in pins:summary['filings_first_pass']=r.json(pins['filings_base'])['statistics']
        summary['overlap_amount_differences']=[dict(term=k,route=rt,unit=u,comparison_rows=n)
            for (k,rt,u),n in sorted(old_differences.items())]
        summary['valuation_inputs']=[dict(pool=p,factor=k,cap_present=cap,amount_present=amt,rows=n)
            for (p,k,cap,amt),n in sorted(intersections.items())]
        if pins.get('old_value_review'):
            review=r.json(pins['old_value_review'])
            with duckdb.connect(config=CONNECT) as audit:
                bind_ref(audit,r,'risk',review['outputs']['audit'])
                summary['old_value_review']=[dict(outcome=k,field_days=n,security_days=unique,issuers=issuers)
                    for k,n,unique,issuers in audit.execute('SELECT decision,count(*),count(DISTINCT(security_id,trade_date)),'
                        'count(DISTINCT security_id) FROM risk GROUP BY 1 ORDER BY 1').fetchall()]
    return summary,rows,examples


def export(summary,rows,*,local=False):
    expected='local_audit' if local else 'complete'
    if summary['stage']!=expected:
        raise ValueError('Only final validation can publish the V9 report')
    buff=StringIO(newline='')
    writer=csv.DictWriter(buff,fieldnames=list(rows[0]),lineterminator='\n')
    writer.writeheader()
    writer.writerows(rows)
    prefix='ml_complete_v9_local' if local else 'ml_complete_v9'
    for name,body in [(prefix+'_monthly.csv',buff.getvalue()),
                      (prefix+'_summary.json',json.dumps(summary,ensure_ascii=False,indent=2)+'\n')]:
        path=PROJECT_ROOT/'docs'/name
        if path.exists() and path.read_text(encoding='utf-8')!=body:
            raise ValueError('Aggregate release conflict '+name)
        if not path.exists():
            with path.open('x',encoding='utf-8',newline='') as handle:
                handle.write(body)
