"""双分母逐日配对，独立核验共同可用单元的来源版本。全程不打开收益列。"""
from datetime import date
from pathlib import Path

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .csmar_age_panel import NAMESPACE,inputs,registration
from .csmar_financial import read
from .csmar_indicator_history import KEYS,POLICY,checkpoint
from .csmar_indicator_pit import dependencies
from .csmar_indicator_quality import sql_output
from .lake import json_new,sha256
from .locking import exclusive_file_lock
from .market_month import file_reference

POOLS="CROSS JOIN (VALUES ('all_frozen'),('price_volume_valid')) pools(pool)"
IN_POOL="(pool='all_frozen' OR price_volume_valid)"


def side_views(con,path,other,cols):
    con.execute("CREATE OR REPLACE TEMP VIEW v_old AS SELECT * FROM read_parquet("+quote(path)+",file_row_number=true)")
    con.execute("CREATE OR REPLACE TEMP VIEW v_new AS SELECT * FROM read_parquet("+quote(other)+",file_row_number=true)")
    key_check=' OR '.join(f'a.{k} IS DISTINCT FROM b.{k}' for k in KEYS)
    bad=con.execute(f"""SELECT count(*) FROM v_old a FULL JOIN v_new b USING(file_row_number)
        WHERE a.security_id IS NULL OR b.security_id IS NULL OR {key_check}""").fetchall()[0][0]
    if bad:
        raise ValueError(f'原候选或物理行序变化 {bad}')
    fields=[]
    for c in cols:
        fields.extend([f'a.{c} AS old_{c}',f'b.{c}',f's.{c}_status AS old_{c}_status',f'b.{c}_status',
                       f's.{c}_day AS old_{c}_day',f'b.{c}_day',f'b.{c}_available'])
    con.execute(f"""CREATE OR REPLACE TEMP TABLE paired AS SELECT b.security_id,b.stock_code,
        b.trade_date::DATE signal_day,b.stage,b.price_volume_valid,a.state_day AS start200,b.state_day AS start250,
        b.report_period,b.report_age_days AS age,b.first_disclosure,s.period::DATE AS old_period,
        s.first_disclosure::DATE AS old_first,{','.join(fields)}
        FROM v_new b JOIN v_old a USING(file_row_number) LEFT JOIN old_states s
        ON s.security_id=a.security_id AND s.starts=a.state_day""")
    flags=' OR '.join(f"""({c}_available IS DISTINCT FROM ({c} IS NOT NULL)::UTINYINT OR
        (({c} IS NOT NULL) IS DISTINCT FROM ({c}_day IS NOT NULL)) OR {c}_day::DATE>=signal_day OR
        ({c} IS NOT NULL AND (age NOT BETWEEN 0 AND 250 OR NOT isfinite({c}))) OR
        (old_{c} IS NOT NULL AND (old_{c} IS DISTINCT FROM {c} OR old_{c}_day IS DISTINCT FROM {c}_day
                                 OR old_{c}_status IS DISTINCT FROM {c}_status)) OR
        (old_{c} IS NULL AND {c} IS NOT NULL AND (old_{c}_status!='stale_report' OR age NOT BETWEEN 201 AND 250)) OR
        (old_{c} IS NULL AND old_{c}_status!='stale_report' AND old_{c}_status IS DISTINCT FROM {c}_status))"""
        for c in cols)
    bad=con.execute(f"""SELECT count(*) FROM paired WHERE old_period IS DISTINCT FROM report_period
        OR old_first IS DISTINCT FROM first_disclosure OR age IS DISTINCT FROM signal_day-report_period
        OR {flags}""").fetchall()[0][0]
    if bad:
        raise ValueError(f'有效集、时点、金额或修订版本存在非年龄差异 {bad}')


def quote(path):
    return "'"+str(path).replace("'","''")+"'"


def mask(cols,old):
    return '+'.join(f'(({old}{c} IS NOT NULL)::INTEGER*{1<<i})' for i,c in enumerate(cols))


def quality_month(con,m,old,new,cols,out):
    side_views(con,old,new,cols)
    fields=','.join(f"('{c}',old_{c} IS NOT NULL,{c} IS NOT NULL,old_{c}_status,{c}_status)" for c in cols)
    con.execute(f"""CREATE OR REPLACE TEMP VIEW units AS SELECT p.security_id,p.signal_day,p.stage,
        p.price_volume_valid,p.age,p.report_period,p.first_disclosure,p.start200,p.start250,u.*
        FROM paired p CROSS JOIN LATERAL (VALUES {fields}) u(indicator,v200,v250,old_reason,new_reason)""")
    con.execute(f"""CREATE OR REPLACE TEMP TABLE masks AS SELECT security_id,stock_code,signal_day,stage,
        price_volume_valid,age,report_period,first_disclosure,{mask(cols,'old_')} AS mask200,{mask(cols,'')} AS mask250
        FROM paired""")
    group_terms=','.join([f"('{c}',(mask200 & {1<<i})!=0,(mask250 & {1<<i})!=0)" for i,c in enumerate(cols)]
                         +["('any',mask200!=0,mask250!=0)","('all_four',mask200=15,mask250=15)"])
    con.execute(f"""CREATE OR REPLACE TEMP VIEW metric AS SELECT m.*,g.* FROM masks m
        CROSS JOIN LATERAL (VALUES {group_terms}) g(indicator,v200,v250)""")
    outputs={}
    def save(name,sql):
        outputs[name]=sql_output(con,sql,out/(name+'.parquet'))
    save('masks','SELECT * FROM masks ORDER BY signal_day,stock_code,security_id')
    save('daily',f"""SELECT signal_day,stage,pool,indicator,count(*) n,count_if(v200) valid200,count_if(v250) valid250,
        count_if(NOT v200 AND v250) recovered,count_if(v200 AND NOT v250) exits FROM metric {POOLS}
        WHERE {IN_POOL} GROUP BY ALL""")
    save('events',f"""SELECT DISTINCT security_id,stage,pool,indicator,report_period,first_disclosure,v200,v250
        FROM metric {POOLS} WHERE {IN_POOL}""")
    save('ages',f"""SELECT stage,pool,indicator,age,quarter(report_period) AS report_quarter,count(*) n,
        count_if(v200) valid200,count_if(v250) valid250,count_if(NOT v200 AND v250) recovered
        FROM metric {POOLS} WHERE {IN_POOL} GROUP BY ALL""")
    save('mix',f"""SELECT stage,pool,indicator,report_period,count(*) n,count_if(v200) valid200,
        count_if(v250) valid250,count_if(v250 AND NOT v200) recovered FROM metric {POOLS}
        WHERE {IN_POOL} GROUP BY ALL""")
    save('changes',"""SELECT security_id,signal_day,indicator,age,report_period,old_reason,new_reason
        FROM units WHERE old_reason IS DISTINCT FROM new_reason""")
    save('transitions',f"""SELECT stage,pool,indicator,old_reason,new_reason,
        CASE WHEN v200 AND v250 THEN 'both_valid' WHEN NOT v200 AND v250 THEN 'stale_recovered'
        WHEN old_reason='stale_report' AND new_reason='stale_report' THEN 'still_stale'
        WHEN old_reason='stale_report' THEN 'stale_other_block' ELSE 'other_unavailable' END transition,
        count(*) n FROM units {POOLS} WHERE {IN_POOL} GROUP BY ALL""")
    save('common',"""SELECT DISTINCT security_id,report_period,indicator,greatest(start200,start250) asof_day
        FROM units WHERE v200 AND v250""")
    n,distinct=con.execute('SELECT count(*),count(distinct(security_id,signal_day)) FROM masks').fetchall()[0]
    if n!=distinct or not n:
        raise ValueError('候选分母错误')
    return outputs,dict(month=m,rows=n)


def lineage(con,old,new,cols):
    specs={s['id'].split('.')[-1]:s for s in read(POLICY)['candidates']}
    periods=[v[0] for v in con.execute('SELECT DISTINCT report_period FROM common').fetchall()]
    recipe=[(p,col,specs[col]['id'].split('.')[1],key,end) for p in periods for col in cols
            for key,end in dependencies(specs[col],p)]
    recipe=pd.DataFrame(recipe,columns=['report_period','indicator','table_name','term','period'])
    con.register('recipes',recipe)
    con.execute("""CREATE TEMP TABLE requests AS SELECT DISTINCT security_id,asof_day,term,period FROM common
        JOIN recipes USING(indicator,report_period)""")
    con.execute("""CREATE TEMP TABLE anchors AS SELECT DISTINCT security_id,report_period AS period,table_name
        FROM common JOIN recipes USING(indicator,report_period)""")
    for tag,parts in [('older',old),('newer',new)]:
        con.read_parquet(parts['terms'],union_by_name=True).create_view('ledger',replace=True)
        con.read_parquet(parts['native'],union_by_name=True).create_view('locator',replace=True)
        con.execute(f"""CREATE TEMP TABLE {tag}_terms AS SELECT r.*,sha256(l.detail) digest
            FROM requests r ASOF LEFT JOIN ledger l ON r.security_id=l.security_id AND r.term=l.term
            AND r.period=l.period AND r.asof_day>=l.first_used""")
        con.execute(f"""CREATE TEMP TABLE {tag}_native AS SELECT a.*,n.member,n."offset" AS source_offset
            FROM anchors a LEFT JOIN locator n ON a.security_id=n.security_id AND a.table_name=n.table_name
            AND a.period=n.period::DATE""")
    for name,keys,fields in [('terms','security_id,asof_day,term,period',['digest']),
                             ('native','security_id,period,table_name',['member','source_offset'])]:
        mismatch=' OR '.join(f'a.{k} IS NULL OR a.{k} IS DISTINCT FROM b.{k}' for k in fields)
        if con.execute(f"""SELECT count(*) FROM older_{name} a FULL JOIN newer_{name} b USING({keys})
                           WHERE {mismatch}""").fetchall()[0][0]:
            raise ValueError(f'共同有效单元的来源版本不一致 {name}')
    return {k:con.execute('SELECT count(*) FROM '+k).fetchall()[0][0] for k in ('requests','anchors')}


def publish_aggregates(con,out):
    outputs={}
    def save(name,query):
        outputs[name]=sql_output(con,query,out/(name+'.parquet'))
    axis="CROSS JOIN LATERAL (VALUES ('full','all'),('year',left(month,4)),('month',month),('stage',stage)) v(axis,period)"
    save('coverage',f"""WITH stats AS (SELECT *,valid200/n r200,valid250/n r250 FROM daily)
        SELECT axis,period,pool,indicator,sum(n)::BIGINT denominator,sum(valid200)::BIGINT valid200,
        sum(valid250)::BIGINT valid250,sum(recovered)::BIGINT recovered,sum(exits)::BIGINT exits,
        sum(valid200)/sum(n) share200,sum(valid250)/sum(n) share250,100*(sum(valid250)-sum(valid200))/sum(n) delta_pp,
        avg(r200) daily_mean200,avg(r250) daily_mean250,quantile_cont(r200,.1) p10_200,quantile_cont(r250,.1) p10_250,
        min(r200) min200,min(r250) min250,arg_min(signal_day,r200 ORDER BY signal_day) min200_day,
        arg_min(signal_day,r250 ORDER BY signal_day) min250_day FROM stats {axis} GROUP BY ALL""")
    save('disclosures',f"""SELECT axis,period,pool,indicator,count(distinct security_id) issuers,
        count(distinct security_id) filter(where v200) issuers200,count(distinct security_id) filter(where v250) issuers250,
        count(distinct security_id) filter(where v250 and not v200) recovered_issuers,
        count(distinct(security_id,report_period,first_disclosure)) filter(where v200) events200,
        count(distinct(security_id,report_period,first_disclosure)) filter(where v250) events250,
        count(distinct(security_id,report_period,first_disclosure)) filter(where v250 and not v200) recovered_events
        FROM events {axis} GROUP BY ALL""")
    save('spring_daily',"""SELECT * FROM daily WHERE substr(month,6,2) IN ('03','04','05') ORDER BY signal_day,pool,indicator""")
    save('spring',"""WITH d AS (SELECT *, row_number() over(partition by month,pool,indicator order by signal_day)
        -row_number() over(partition by month,pool,indicator,recovered>0 order by signal_day) grp
        FROM daily WHERE substr(month,6,2) IN ('03','04','05')), runs AS
        (SELECT month,pool,indicator,grp,count(*) length FROM d WHERE recovered>0 GROUP BY ALL)
        SELECT month,pool,indicator,count(*) sessions,count_if(recovered>0) affected_sessions,
        coalesce((SELECT max(length) FROM runs r WHERE (r.month,r.pool,r.indicator)=(d.month,d.pool,d.indicator)),0)
        longest_consecutive_gap,sum(recovered)::BIGINT recovered,min(valid200/n) worst200,min(valid250/n) worst250,
        arg_min(signal_day,valid200/n ORDER BY signal_day) worst200_day,arg_min(signal_day,valid250/n ORDER BY signal_day)
        worst250_day FROM d GROUP BY month,pool,indicator""")
    con.execute("""CREATE TEMP TABLE age_weights AS SELECT pool,indicator,age,report_quarter,kind,sum(num)::BIGINT n
        FROM ages CROSS JOIN LATERAL (VALUES ('selected',n),('valid200',valid200),('valid250',valid250),
        ('recovered',recovered)) v(kind,num) WHERE num>0 GROUP BY ALL""")
    save('age_bins',"""SELECT pool,indicator,kind,report_quarter,CASE WHEN age IS NULL THEN 'no_period'
        WHEN age<=90 THEN '0-90' WHEN age<=180 THEN '91-180' WHEN age<=200 THEN '181-200'
        WHEN age<=225 THEN '201-225' WHEN age<=250 THEN '226-250' ELSE 'over250' END age_bin,sum(n)::BIGINT n
        FROM age_weights GROUP BY ALL""")
    save('age_percentiles',"""WITH counts AS (SELECT pool,indicator,kind,age,sum(n) n FROM age_weights
        WHERE age IS NOT NULL GROUP BY ALL), cdf AS (SELECT *,sum(n) OVER w cum,sum(n) OVER
        (PARTITION BY pool,indicator,kind) total FROM counts WINDOW w AS (PARTITION BY pool,indicator,kind ORDER BY age))
        SELECT pool,indicator,kind,min(age) filter(where cum>=.5*total) median,min(age) filter(where cum>=.9*total) p90,
        min(age) filter(where cum>=.99*total) p99,max(age) maximum FROM cdf GROUP BY ALL""")
    save('migration',"""SELECT pool,indicator,transition,old_reason,new_reason,sum(n)::BIGINT n
        FROM transitions GROUP BY ALL""")
    return outputs


def acceptance_context(settings):
    reader,cfg,path,new,old_months,new_months,prior,parts=inputs(settings)
    deps=dict(panel=file_reference(settings,path),parent=new['dependencies']['parent_panel'],
              registration=new['dependencies']['registration'],implementation=sha256(Path(__file__)))
    root=settings.reports/NAMESPACE/'quality'/fingerprint(deps)
    return reader,cfg,new,old_months,new_months,prior,parts,deps,root


def accept(settings):
    reader,cfg,panel,older,newer,prior,parts,deps,root=acceptance_context(settings)
    with exclusive_file_lock(settings.state/(NAMESPACE+'-accept.lock')),duckdb.connect(config={'threads':3,
            'memory_limit':'2200MB','temp_directory':str(root/'temp')}) as con:
        root.mkdir(parents=True,exist_ok=True)
        con.execute("SET TimeZone='Asia/Shanghai'")
        con.read_parquet(prior['states'],union_by_name=True).create_view('old_states')
        months={}
        for m,path in newer.items():
            dest=root/'months'/m
            checkpoint(settings,reader,dest,dict(study=fingerprint(deps),month=m),
                       lambda out:quality_month(con,m,older[m],path,panel['columns'],out))
            months[m]=file_reference(settings,dest/'manifest.json')
        def summarize(out):
            for k in ('daily','events','ages','transitions','common'):
                files=[str(reader.file(reader.json(r)['outputs'][k])) for r in months.values()]
                selects=[f"SELECT *, '{m}' AS month FROM read_parquet({quote(path)})" for m,path in zip(months,files)]
                con.execute('CREATE TEMP VIEW '+k+' AS '+' UNION ALL '.join(selects))
            common=lineage(con,prior,parts,panel['columns'])
            outputs=publish_aggregates(con,out)
            n=con.execute("SELECT sum(n)::BIGINT FROM daily WHERE pool='all_frozen' AND indicator='all_four'").fetchall()[0][0]
            if len(months)!=70 or n!=6939945 or not all(common.values()):
                raise ValueError('70个月分母或版本对账未完成')
            return outputs,dict(rows=n,months=len(months),**common)
        summary=checkpoint(settings,reader,root/'summary',dict(study=fingerprint(deps),months=fingerprint(months)),summarize)
        result=root/'manifest.json'
        release=dict(kind='csmar_four_age_quality',dependencies=deps,months=months,
                     outputs=summary['outputs'],checks=summary['statistics'])
        if result.exists():
            if read(result)!=release:
                raise ValueError('已有验收不一致')
        else:
            json_new(result,release)
        return result


def checked(settings):
    reader,cfg,panel,older,newer,_,_,deps,root=acceptance_context(settings)
    path=root/'manifest.json'
    q=reader.json(file_reference(settings,path))
    if q['dependencies']!=deps or set(q['months'])!=set(newer) or q['checks']['rows']!=6939945 or not q['checks']['requests']:
        raise ValueError('需要同一来源的完整配对验收')
    for ref in q['outputs'].values():
        reader.file(ref)
    masks={m:str(reader.file(reader.json(v)['outputs']['masks'])) for m,v in q['months'].items()}
    return reader,cfg,path,q,older,newer,masks
