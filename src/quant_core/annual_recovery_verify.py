"""Independent same-key replay of the annual-report supplement and its residual list."""
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path

import duckdb

from .annual_recovery_queue import NAME, RELEASE
from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_indicator_history import checkpoint
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_queue import CONNECT, bind_ref, read
from .ml_finance_panel import FEATURE_NAMES
from .profit_pilot import RELEASE as PILOT, baseline, merged_month, numbered
from .published_experiments import PublicationReader
from .style_panel import save


KEY = 'ord,security_id,stock_code,trade_date'
TTM = ('parent_profit_ttm_cny','consolidated_profit_ttm_cny')
MONEY = (*TTM,'assets_end_cny','assets_prior_end_cny','parent_equity_end_cny','parent_equity_prior_end_cny',
         'revenue_ytd_cny','prior_revenue_ytd_cny','consolidated_profit_ytd_cny')
FORMULAS = {
    'ep':('parent_profit_ttm_cny','vendor_positive_market_cap_cny'),
    'parent_roe_ttm':('parent_profit_ttm_cny','CASE WHEN parent_equity_end_cny>0 AND parent_equity_prior_end_cny>0 '
                       'THEN (parent_equity_end_cny+parent_equity_prior_end_cny)/2 END'),
    'roa_ttm':('consolidated_profit_ttm_cny','CASE WHEN assets_end_cny>0 AND assets_prior_end_cny>0 '
                 'THEN (assets_end_cny+assets_prior_end_cny)/2 END'),
    'revenue_yoy':('revenue_ytd_cny-prior_revenue_ytd_cny','abs(prior_revenue_ytd_cny)'),
    'leverage':('CASE WHEN liabilities_end_cny>=0 THEN liabilities_end_cny END','assets_end_cny'),
    'bp':('ordinary_book_cny','vendor_positive_market_cap_cny'),
    'cash_profit':('operating_cashflow_ytd_cny','abs(consolidated_profit_ytd_cny)')}


def reject(con, query, reason):
    if con.execute('SELECT EXISTS('+query+')').fetchall()[0][0]:
        raise ValueError(reason)


def bind_month(con,reader,base_ref,pilot_ref,new_ref):
    merged_month(con, reader, base_ref, pilot_ref)
    con.fetchall()
    numbered(con, reader, 'v9_money', reader.json(base_ref)['outputs']['financial_inputs'])
    bind_ref(con,reader,'pilot_ttm',reader.json(pilot_ref)['outputs']['profit_amount_updates'])
    out=reader.json(new_ref)['outputs']
    for name,table in [('factor_changes','patch'),('amount_changes','amount_patch'),('remaining_reasons','why_new')]:
        bind_ref(con,reader,table,out[name])
    for table in ('endpoint_revisions','roa_revisions'):
        bind_ref(con,reader,table,out[table])
        reject(con,f'SELECT 1 FROM {table} GROUP BY ord HAVING count(*)>1','Duplicate value correction')
    bind_ref(con,reader,'flag_patch',out['flag_changes'])
    reject(con,'SELECT ord FROM flag_patch GROUP BY ord HAVING count(*)>1','Duplicate loss flag')
    reject(con,f"""SELECT 1 FROM flag_patch x LEFT JOIN pilot_features f USING({KEY})
        LEFT JOIN amount_patch a ON a.ord=x.ord AND a.field='consolidated_profit_ytd_cny' AND a.role='cash_net'
        WHERE f.ord IS NULL OR f.loss_flag IS NOT NULL OR x.flag IS DISTINCT FROM 'loss_flag'
        OR x.old_value IS NOT NULL OR x.new_value IS NULL OR a.ord IS NULL OR x.new_value<>(a.new_value<0)
        OR (x.pub,x.witness,x.report_period) IS DISTINCT FROM (a.pub,a.witness,a.report_period)""",'Invalid loss flag')
    con.execute("""CREATE OR REPLACE TEMP VIEW before_money AS WITH t AS (
        SELECT ord,security_id,stock_code,trade_date,report_period,
            max(new_final) FILTER(WHERE family='parent') AS parent_ttm,
            max(new_final) FILTER(WHERE family='consolidated') AS net_ttm FROM pilot_ttm GROUP BY ALL)
        SELECT m.* REPLACE(coalesce(m.parent_profit_ttm_cny,t.parent_ttm) AS parent_profit_ttm_cny,
                coalesce(m.consolidated_profit_ttm_cny,t.net_ttm) AS consolidated_profit_ttm_cny)
        FROM v9_money m LEFT JOIN t USING(ord,security_id,stock_code,trade_date,report_period)""")
    for tag,table,source,name,cols in [('money','amount_patch','before_money','field',{k:k for k in MONEY}),
                                      ('features','patch','pilot_features','factor',FEATURE_NAMES)]:
        allowed=','.join("'"+k+"'" for k in cols)
        reject(con,f'SELECT 1 FROM {table} GROUP BY ord,{name} HAVING count(*)>1','Duplicate '+tag+' patch')
        reject(con,f"""SELECT 1 FROM {table} x LEFT JOIN {source} s USING({KEY}) WHERE s.ord IS NULL
            OR x.old_value IS NOT NULL OR NOT coalesce(isfinite(x.new_value),false)
            OR x.{name} IS NULL OR x.{name} NOT IN ({allowed})""",'Invalid '+tag+' patch')
        cases=' '.join(f"WHEN '{key}' THEN s.{col}" for key,col in cols.items())
        reject(con,f'SELECT 1 FROM {table} x JOIN {source} s USING({KEY}) WHERE CASE x.{name} {cases} END IS NOT NULL',
               'Supplement attempted to replace an existing '+tag+' value')
        pivot=','.join(f"max(new_value) FILTER(WHERE {name}='{key}') AS {col}" for key,col in cols.items())
        replace=','.join(f'coalesce(s.{col},p.{col}) AS {col}' for col in cols.values())
        extra_join=''
        if tag=='features':
            extra_join=' LEFT JOIN flag_patch z USING(ord)'
            replace+=',coalesce(s.loss_flag,z.new_value) AS loss_flag'
            extra_join+=' LEFT JOIN roa_revisions rev USING(ord)'
            replace=replace.replace('coalesce(s.consolidated_roa_ttm,p.consolidated_roa_ttm)',
                                    'coalesce(rev.new_value,s.consolidated_roa_ttm,p.consolidated_roa_ttm)')
        else:
            extra_join=' LEFT JOIN endpoint_revisions rev USING(ord)'
            replace=replace.replace('coalesce(s.assets_prior_end_cny,p.assets_prior_end_cny)',
                                    'coalesce(rev.new_value,s.assets_prior_end_cny,p.assets_prior_end_cny)')
        con.execute(f"""CREATE OR REPLACE TEMP TABLE annual_{tag} AS WITH p AS
            (SELECT ord,{pivot} FROM {table} GROUP BY ord)
            SELECT s.* REPLACE({replace}) FROM {source} s LEFT JOIN p USING(ord){extra_join} ORDER BY ord""").fetchall()


def evidence_checks(con):
    for table in ('patch','amount_patch'):
        reject(con,f"""SELECT 1 FROM {table} p LEFT JOIN before_money f USING({KEY},report_period)
           WHERE f.ord IS NULL OR f.first_disclosure IS NULL OR f.first_disclosure>=p.trade_date
              OR p.trade_date::DATE-f.report_period NOT BETWEEN 0 AND 250
              OR nullif(p.witness,'') IS NULL OR p.pub IS NULL OR p.pub>=p.trade_date
              OR p.last_day<p.trade_date OR NOT EXISTS(SELECT 1 FROM scope s
                 WHERE (s.sid,s.carrier)=(p.security_id,p.report_period))""",'Clock, field provenance or cohort mismatch')
    reject(con,"""SELECT 1 FROM amount_patch WHERE field IN ('parent_profit_ttm_cny','consolidated_profit_ttm_cny')
        AND (month(report_period) NOT IN (3,6,9) OR part IS DISTINCT FROM make_date(year(report_period)-1,12,31)
        OR current_amount IS NULL OR fy_amount IS NULL OR prior_amount IS NULL
        OR abs(new_value-(current_amount+fy_amount-prior_amount))>.001)""",'Incomplete or mismatched TTM calculation')
    numer=' '.join(f"WHEN '{k}' THEN ({n})" for k,(n,d) in FORMULAS.items())
    denom=' '.join(f"WHEN '{k}' THEN ({d})" for k,(n,d) in FORMULAS.items())
    reject(con,f"""SELECT 1 FROM (SELECT p.*,CASE factor {numer} END calc_n,CASE factor {denom} END calc_d
        FROM patch p JOIN annual_money m USING({KEY},report_period)) s WHERE calc_n IS NULL OR
        NOT coalesce(calc_d>0,false) OR numerator IS NULL OR denominator IS NULL OR abs(calc_n-numerator)>.001
        OR abs(calc_d-denominator)>.001 OR abs(new_value-calc_n/calc_d)>1e-12*greatest(1,abs(new_value))""",
        'Factor does not reproduce from the released, dated amounts')


def match_field_proofs(con):
    """Every restored financial amount must match its own dated source document and field."""
    common="""e.sid=x.security_id AND e.part=x.part AND e.term=x.term AND e.pub<x.trade_date
        AND (e.last_day IS NULL OR e.last_day>=x.trade_date) AND e.witness<>'' AND e.route<>''
        AND contains(x.witness,e.witness) AND list_contains(string_split(x.route,'|'),e.route)"""
    reject(con,f"""SELECT 1 FROM amount_patch x WHERE field IN ('parent_profit_ttm_cny','consolidated_profit_ttm_cny')
        AND (term IS DISTINCT FROM CASE field WHEN 'parent_profit_ttm_cny' THEN 'parent_profit' ELSE 'profit' END
        OR NOT EXISTS(SELECT 1 FROM primary_evidence e WHERE {common} AND e.amt::DOUBLE=x.fy_amount::DOUBLE))""",
        'Annual profit did not match its approved historical source')
    reject(con,f"""SELECT 1 FROM amount_patch x JOIN before_money f USING({KEY},report_period)
        WHERE field NOT IN ('parent_profit_ttm_cny','consolidated_profit_ttm_cny') AND NOT EXISTS
        (SELECT 1 FROM companion_evidence e WHERE {common} AND e.role=x.role AND e.template=f.kind
         AND e.report_period=x.report_period AND e.amt::DOUBLE=x.new_value::DOUBLE)""",
        'Companion amount did not match its approved role, date and source')
    reject(con,f"""SELECT 1 FROM endpoint_revisions x LEFT JOIN before_money b USING({KEY},report_period)
        WHERE b.ord IS NULL OR b.assets_prior_end_cny IS DISTINCT FROM x.old_value OR x.field<>'assets_prior_end_cny'
          OR NOT coalesce(isfinite(x.new_value),false) OR x.part IS DISTINCT FROM last_day(x.report_period-INTERVAL '1 year')
          OR x.trade_date<=x.pub OR x.trade_date>x.last_day OR x.new_value=x.old_value
          OR NOT EXISTS(SELECT 1 FROM original_asset_events e WHERE e.security_id=x.security_id
                AND (e.stated_period,e.event_day,e.ReportObject,e.SubjectType,e.AccountingSubjectCode,e.state_role,e.column_role)=
                    (x.part,x.pub,'1','2','A001000000','A','closing')
                AND e.before_yuan::DOUBLE=x.old_value AND e.after_yuan::DOUBLE=x.new_value
                AND e.before_yuan+e.adjustment_yuan=e.after_yuan AND contains(x.witness,e.ann_locator))""",
        'Restated closing balance failed its independent correction check')
    reject(con,f"""SELECT 1 FROM roa_revisions x LEFT JOIN endpoint_revisions e USING({KEY},report_period)
        LEFT JOIN before_money f USING({KEY},report_period) LEFT JOIN pilot_features b USING({KEY})
        WHERE e.ord IS NULL OR x.factor<>'roa_ttm' OR x.old_value IS DISTINCT FROM b.consolidated_roa_ttm
        OR x.numerator IS NULL OR x.numerator IS DISTINCT FROM f.consolidated_profit_ttm_cny
        OR x.new_value IS NULL OR x.new_value=x.old_value OR x.denominator IS DISTINCT FROM (f.assets_end_cny+e.new_value)/2
        OR abs(x.old_value-x.numerator/((f.assets_end_cny+e.old_value)/2))>1e-12
        OR abs(x.new_value-x.numerator/x.denominator)>1e-12""",'ROA correction formula differs')


def coverage_counts(con):
    rules={**{k:[v] for k,v in FEATURE_NAMES.items()},'all_eight':list(FEATURE_NAMES.values())}
    newjoint=' AND '.join(f'isfinite(a.{v})' for v in FEATURE_NAMES.values())
    oldjoint=' AND '.join(f'isfinite(b.{v})' for v in FEATURE_NAMES.values())
    expr=[]
    for members in rules.values():
        for a in ('b','a'):
            expr.append('count_if('+' AND '.join(f'isfinite({a}.{col})' for col in members)+')')
    query=f'SELECT b.price_volume_valid,count(*),{",".join(expr)} FROM pilot_features b JOIN annual_features a USING({KEY}) GROUP BY 1'
    rows=con.execute(query).fetchall()
    result=[]
    for pool in ('all','price_volume'):
        group=[row for row in rows if pool=='all' or row[0]]
        den=sum(row[1] for row in group)
        for i,factor in enumerate(rules):
            before=sum(row[2+2*i] or 0 for row in group)
            after=sum(row[3+2*i] or 0 for row in group)
            result.append(dict(pool=pool,factor=factor,denominator=den,before=before,after=after,
                               added=after-before,exited=0))
    ids=con.execute(f"""SELECT DISTINCT a.security_id FROM annual_features a JOIN pilot_features b USING({KEY})
        WHERE a.price_volume_valid AND {newjoint} AND NOT coalesce(({oldjoint}),false)""").fetchall()
    return result,{x[0] for x in ids}


def publish_verify(settings,refs):
    reader=PublicationReader(settings)
    _,ms=baseline(reader)
    pilot=read(PILOT)
    priors=reader.json(reader.json(pilot['panel'])['outputs']['months'])
    panel=reader.json(refs['panel'])
    index=reader.json(panel['outputs']['months'])
    queue=reader.json(refs['queue'])
    if set(ms)!=set(index) or len(index)!=70 or queue['dependencies']['pilot']!=pilot['panel']:
        raise ValueError('Incomplete annual release')
    evidence_scope=queue['outputs']['scope']
    for name in ('profit','companions'):
        evidence=reader.json(refs[name])
        if evidence['dependencies']['queue']!=refs['queue']:
            raise ValueError('Evidence file belongs to another cohort')
    for name in ('profit','companions','queue'):
        if refs[name] not in panel['dependencies'].values():
            raise ValueError('Unpinned evidence input: '+name)
    deps=dict(panel=refs['panel'],queue=refs['queue'],profit=refs['profit'],companions=refs['companions'],
              pilot=pilot['panel'],engine=sha256(Path(__file__)))
    folder=settings.reports/NAME/'quality'/fingerprint(deps)
    def produce(out):
        totals=defaultdict(Counter)
        months=[]
        joined=set()
        benefited=set()
        with duckdb.connect(config=CONNECT) as con:
            bind_ref(con,reader,'scope',evidence_scope)
            bind_ref(con,reader,'initial',queue['outputs']['pending'])
            bind_ref(con,reader,'primary_evidence',reader.json(refs['profit'])['outputs']['approved_fy'])
            bind_ref(con,reader,'companion_evidence',reader.json(refs['companions'])['outputs']['approved'])
            from .ml_disclosure_queue import V4
            v4history=reader.json(read(V4)['history'])
            bind_ref(con,reader,'original_asset_events',reader.json(v4history['dependencies']['catalog'])['events'])
            con.execute("""CREATE TEMP TABLE scope_days AS SELECT x.security_id,x.trade_date,x.report_period,s.part,
                count(*) AS missing_before FROM initial x JOIN (SELECT DISTINCT sid,part,carrier FROM scope) s
                ON (x.security_id,x.report_period)=(s.sid,s.carrier) WHERE x.price_volume_valid GROUP BY ALL""")
            if con.execute('SELECT count(*),count(DISTINCT(security_id,trade_date)) FROM scope_days').fetchall()[0]!=(36533,36533):
                raise ValueError('Duplicate or missing eligible cohort day')
            choice=' '.join(f"WHEN '{k}' THEN f.{v}" for k,v in FEATURE_NAMES.items())
            for i,m in enumerate(sorted(ms)):
                deps_month=reader.json(index[m])['dependencies']
                if (deps_month.get('month'),deps_month.get('v9'),deps_month.get('pilot'))!=(m,ms[m],priors[m]):
                    raise ValueError('Month does not point to its frozen source')
                bind_month(con,reader,ms[m],priors[m],index[m])
                evidence_checks(con)
                match_field_proofs(con)
                rows,issuers=coverage_counts(con)
                changes=con.execute("""SELECT count(*),count_if(price_volume_valid) FROM roa_revisions""").fetchall()[0]
                assets=con.execute("""SELECT count(*),count_if(price_volume_valid) FROM endpoint_revisions""").fetchall()[0]
                flags=con.execute("""SELECT count(*),count_if(price_volume_valid) FROM flag_patch""").fetchall()[0]
                if i==0:
                    ancillary={k:Counter() for k in ('all','price_volume')}
                for idx,pool in enumerate(('all','price_volume')):
                    ancillary[pool].update(assets_prior_end_corrected=assets[idx] or 0,
                        roa_values_corrected=changes[idx] or 0,loss_flags_restored=flags[idx] or 0)
                counts=reader.json(ms[m])['statistics']
                if {x['pool']:x['denominator'] for x in rows if x['factor']=='all_eight'}!={
                        'all':counts['rows'],'price_volume':counts['price_volume']}:
                    raise ValueError('Candidate order or population mismatch in '+m)
                joined.update(issuers)
                benefited.update(x[0] for x in con.sql('SELECT DISTINCT security_id FROM patch WHERE price_volume_valid').fetchall())
                for row in rows:
                    row['corrected_nonnull']=(changes[0 if row['pool']=='all' else 1] or 0) if row['factor']=='roa_ttm' else 0
                    months.append(dict(month=m,**row))
                    totals[row['pool'],row['factor']].update({k:row[k] for k in ('denominator','before','after','added','exited','corrected_nonnull')})
                reject(con,"""SELECT 1 FROM why_new GROUP BY ord,factor HAVING count(*)>1""",'Duplicate reason')
                reject(con,f"""SELECT 1 FROM why_new w LEFT JOIN annual_features f USING({KEY})
                    WHERE f.ord IS NULL OR coalesce(isfinite(CASE w.factor {choice} END),false)""",'Reason for valid cell')
                sql=f"""SELECT g.* REPLACE(CASE WHEN g.factor='bp' AND g.reason='dated_parent_equity_missing'
                            AND a.parent_equity_end_cny IS NOT NULL AND a.ordinary_book_cny IS NULL
                            THEN 'ordinary_equity_scope_or_version' ELSE coalesce(w.reason,g.reason) END AS reason)
                        FROM initial g JOIN annual_features f USING({KEY}) JOIN annual_money a USING({KEY})
                        LEFT JOIN why_new w USING({KEY},factor) WHERE g.month_key=? AND
                        NOT coalesce(isfinite(CASE g.factor {choice} END),false)"""
                con.execute(('CREATE TEMP TABLE remaining AS ' if i==0 else 'INSERT INTO remaining ')+sql,[m]).fetchall()
            reasons=con.sql("""SELECT price_volume_valid,factor,reason,count(*) n FROM remaining GROUP BY ALL""").fetchall()
            pools=[('all',False),('price_volume',True)]
            summary_reasons=[]
            for pool,valid in pools:
                cnt=Counter()
                for flag,k,reason,n in reasons:
                    if not valid or flag:
                        cnt[k,reason]+=n
                for (k,reason),n in cnt.most_common():
                    summary_reasons.append(dict(pool=pool,factor=k,reason=reason,days=n))
                for k in FEATURE_NAMES:
                    v=totals[pool,k]
                    if sum(n for (factor,_),n in cnt.items() if factor==k)!=v['denominator']-v['after']:
                        raise ValueError('Missing reason reconciliation for '+k)
            con.execute("""CREATE TEMP TABLE by_day AS SELECT security_id,trade_date,price_volume_valid,
                string_agg(factor,',' ORDER BY factor) missing FROM remaining GROUP BY 1,2,3""").fetchall()
            combos=con.sql("""SELECT price_volume_valid,missing,count(*) FROM by_day GROUP BY 1,2""").fetchall()
            by_combo=[]
            for pool,valid in pools:
                count=Counter()
                for flag,key,n in combos:
                    if not valid or flag:
                        count[key]+=n
                by_combo.extend(dict(pool=pool,missing=k,days=n) for k,n in count.most_common())
                v=totals[pool,'all_eight']
                if sum(count.values())!=v['denominator']-v['after']:
                    raise ValueError('Remaining stock-day combination totals do not reconcile')
            proc=con.sql("""SELECT count(DISTINCT security_id),count(DISTINCT(security_id,trade_date))
                        FROM remaining WHERE price_volume_valid""").fetchall()[0]
            v=totals['price_volume','all_eight']
            if (v['denominator'],v['before'])!=(6566854,5953885) or totals['all','all_eight']['before']!=6210254:
                raise ValueError('Pilot baseline changed')
            frozen=read(PROJECT_ROOT/'docs/profit_pilot_v1_summary.json')
            if frozen['panel']!=pilot['panel']['sha256'] or any(
                totals[k['pool'],k['factor']]['before']!=k['after'] for k in frozen['coverage']):
                raise ValueError('One or more baseline factor counts differ from the previous verified release')
            con.execute("""CREATE TEMP TABLE cohort_days AS SELECT s.*,coalesce(n.missing,0) missing_after
                FROM scope_days s LEFT JOIN (SELECT security_id,trade_date,count(*) missing FROM remaining
                WHERE price_volume_valid GROUP BY 1,2) n USING(security_id,trade_date)""")
            con.execute("""CREATE TEMP TABLE annual_cases AS SELECT security_id,part AS fiscal_year_end,
                count(DISTINCT report_period) AS main_periods,count(*) AS initially_missing_days,
                count_if(missing_before>missing_after) AS days_with_any_gain,count_if(missing_after=0) AS joint_added,
                count_if(missing_after>0) AS still_missing_days FROM cohort_days GROUP BY 1,2""")
            nc,ny,joint=con.execute("""SELECT count(DISTINCT security_id),count(*),sum(joint_added)
                FROM annual_cases""").fetchall()[0]
            if (nc,ny,joint)!=(170,196,v['added']):
                raise ValueError('Issuer-year closures disagree with new coverage')
            summary=dict(version=NAME,parent=pilot['panel']['sha256'],panel=refs['panel']['sha256'],
                         issuers_benefited=len(benefited),issuers_new_joint=len(joined),remaining_issuers=proc[0],
                         reviewed_issuer_years=ny,cohort_initially_missing=36533,cohort_joint_added=joint,ancillary=ancillary,
                         remaining_eligible_days=proc[1],coverage=[dict(pool=p,factor=k,**v) for (p,k),v in totals.items()],
                         reasons=summary_reasons,combinations=by_combo)
            paths={k:out/v for k,v in [('summary','summary.json'),('monthly','monthly.csv'),
                   ('remaining','remaining.parquet'),('issuers','issuers.parquet'),('company_list','company_list.csv'),
                   ('issuer_year_cases','issuer_year_cases.csv')]}
            paths['summary'].write_text(json.dumps(summary,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
            with paths['monthly'].open('w',encoding='utf-8',newline='') as stream:
                writer=csv.DictWriter(stream,fieldnames=list(months[0]),lineterminator='\n')
                writer.writeheader()
                writer.writerows(months)
            save(con,'FROM remaining ORDER BY month_key,ord,factor',paths['remaining'])
            bind_ref(con,reader,'old_issuers',queue['outputs']['issuers'])
            con.execute("""CREATE TEMP TABLE issuer_status AS SELECT o.*,coalesce(r.days,0) AS remaining_days,
                o.eligible_missing_days-coalesce(r.days,0) AS joint_added FROM old_issuers o LEFT JOIN
                (SELECT security_id,count(*) AS days FROM by_day WHERE price_volume_valid GROUP BY 1) r USING(security_id)
                ORDER BY remaining_days DESC,security_id""")
            save(con,'FROM issuer_status ORDER BY remaining_days DESC,security_id',paths['issuers'])
            con.execute('COPY (FROM issuer_status ORDER BY remaining_days DESC,security_id) TO ? (HEADER,FORMAT CSV)',
                        [str(paths['company_list'])])
            con.execute('COPY (FROM annual_cases ORDER BY still_missing_days DESC,security_id,fiscal_year_end) TO ? (HEADER,FORMAT CSV)',
                        [str(paths['issuer_year_cases'])])
            return paths,dict(months=70,issuers=proc[0],eligible_remaining=proc[1])
    if (folder/'manifest.json').is_file():
        result=read(folder/'manifest.json')
        if result['dependencies']!=deps:
            raise ValueError('Published quality inputs differ')
        for output in result['outputs'].values():
            reader.file(output)
    else:
        with exclusive_file_lock(settings.state/(NAME+'-verify.lock')):
            checkpoint(settings,reader,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')


def load_month(settings,month,*,view='model_features',price_volume_only=False):
    reader=PublicationReader(settings)
    _,original=baseline(reader)
    if month not in original or view not in ('model_features','financial_inputs'):
        raise ValueError('Unknown annual release month or view')
    pins=read(RELEASE)
    quality=reader.json(pins['quality'])
    if not pins['published'] or quality['dependencies']['panel']!=pins['panel']:
        raise ValueError('Unverified annual recovery panel')
    pilot=read(PILOT)
    previous=reader.json(reader.json(pilot['panel'])['outputs']['months'])
    current=reader.json(reader.json(pins['panel'])['outputs']['months'])
    with duckdb.connect(config=CONNECT) as con:
        bind_month(con,reader,original[month],previous[month],current[month])
        table='annual_features' if view=='model_features' else 'annual_money'
        where=' WHERE price_volume_valid' if price_volume_only else ''
        return con.execute('SELECT * EXCLUDE(ord) FROM '+table+where+' ORDER BY ord').fetchdf()
