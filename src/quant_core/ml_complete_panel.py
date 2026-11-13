"""Project dated V9 field versions onto immutable V8 candidate keys, with independent gap accounting."""
from pathlib import Path
import duckdb

from .bulk_month import fingerprint
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import json_new,sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_queue import NAME,BITS,CONNECT,PROJECT_ROOT,bind_ref,issues_sql
from .ml_coverage_queue import ROLES,PERIODS
from .ml_coverage_panel import GROUPS
from .ml_disclosure_queue import RELEASE as V8,V4,V6,V7
from .ml_disclosure_evidence import public_rows
from .financial_filing_campaign import date_evidence
from .ml_disclosure_filings import period_end
from .ml_finance_panel import FEATURE_NAMES,ratio
from .ml_finance_periods import ttm_sql
from .published_experiments import PublicationReader
from .style_coverage_sources import bind
from .style_panel import save

INPUTS={'parent_final':'parent_profit_ttm_cny','net_final':'consolidated_profit_ttm_cny','cash_net':'consolidated_profit_ytd_cny',
        'ocf':'operating_cashflow_ytd_cny','income':'revenue_ytd_cny','income_py':'prior_revenue_ytd_cny',
        'assets':'assets_end_cny','assets_py':'assets_prior_end_cny','equity':'parent_equity_end_cny',
        'equity_py':'parent_equity_prior_end_cny','liabilities':'liabilities_end_cny','book':'ordinary_book_cny','cap':'vendor_positive_market_cap_cny'}


def empty_revenue_pairs(c):
    c.execute("""CREATE OR REPLACE TEMP TABLE sector_pairs(sid VARCHAR,part DATE,prior_part DATE,template VARCHAR,
        entity VARCHAR,pub DATE,cutoff DATE,current_amt DECIMAL(32,2),prior_amt DECIMAL(32,2),lo DATE)""")


def tables(c,r,pins,ev):
    h=r.json(read(V4)['history']);wide=r.json(r.json(h['dependencies']['catalog'])['dependencies']['wide'])
    bind_ref(c,r,'proofs',ev['outputs']['proofs'])
    if 'financial_revenue_pairs' in ev['outputs']:
        bind_ref(c,r,'sector_pairs',ev['outputs']['financial_revenue_pairs'])
    else:
        empty_revenue_pairs(c)
    bind_ref(c,r,'market9',r.json(pins['market'])['outputs']['market'])
    bind_ref(c,r,'pieces',r.json(read(V4)['periods'])['outputs']['components'])
    bind_ref(c,r,'scope_events',r.json(read(V6)['versions'])['outputs']['comparison_guards'])
    bind_ref(c,r,'review',r.json(read(V6)['versions'])['outputs']['assessment'])
    sector=r.json(read(PROJECT_ROOT/'config/csmar_sector_release_v1.json')['supplement'])
    bind_ref(c,r,'old_classes',sector['outputs']['classes'])
    from .ml_finance_periods import classify
    classify(c,r,h['dependencies']['catalog'])
    c.execute("""CREATE TEMP TABLE source_classes AS SELECT sid,part,min(template) kind FROM proofs GROUP BY 1,2
        HAVING count(DISTINCT template)=1 AND min(template)='general_only'
        AND count(DISTINCT term) FILTER(WHERE term IN ('assets','liabilities','parent_equity'))>=2
        AND count(DISTINCT term) FILTER(WHERE term IN ('profit','parent_profit','revenue'))>=2""")
    for alias,t in [('returns5','FI_T5'),('growth8','FI_T8')]:
        bind(c,t,[r.file(p['parquet']) for p in wide['parts'][t].values()])
        c.execute(f"""CREATE TEMP VIEW {alias} AS SELECT * FROM {t} WHERE Typrep='A' AND Source='0'
                     QUALIFY count(*) OVER(PARTITION BY Stkcd,Accper)=1""")
    # Identity-confirmed financial packages only enter when an actual issuer/period reference can be located.
    bind_ref(c,r,'dated_reports',ev['outputs']['main_dates'])
    # A remote failure affects a security-day only if the file can answer its missing component.
    failures=[]
    all_public=[];unavailable=[]
    if 'filings' in pins and 'filings' in ev['dependencies']:
        src=r.json(pins['filings'])['outputs']
        bind_ref(c,r,'links9',src['links'])
        bind_ref(c,r,'traces9',src['traces'])
        c.execute("""CREATE TEMP TABLE blocked_files AS SELECT l.stock_code,l.report_period,l.term,l.part,l.lo,l.hi,
            min(t.id) FILTER(WHERE t.status='source_unavailable') witness,
            bool_or(t.status<>'source_unavailable') has_source FROM links9 l JOIN traces9 t USING(id) GROUP BY ALL""")
        d=r.json(r.json(pins['directory'])['outputs']['directory'])
        for item in d['documents']:
            if not item.get('url') or not date_evidence(item):continue
            key=item.get('quarter')
            is_offer=item.get('offering') in ('formal_issuance','published_prospectus_intent','financial_review_attachment')
            if key and item.get('kind') in ('report','corrected_report') or is_offer:
                all_public.append((item['symbol'],item['announced_on'],period_end(key) if key else None,item['url']))
        for item in d.get('failures',[]):
            unavailable.extend((sid,item.get('lo','2019-01-01'),item.get('hi','2026-10-31')) for sid in item['codes'])
    else:
        public_rows(c,failures,'blocked_files',dict(stock_code='VARCHAR',report_period='DATE',term='VARCHAR',
            part='DATE',lo='DATE',hi='DATE',witness='VARCHAR',has_source='BOOLEAN'))
    public_rows(c,all_public,'possible_public',dict(code='VARCHAR',pub='DATE',period='DATE',url='VARCHAR'))
    public_rows(c,unavailable,'unresolved_directory',dict(symbol='VARCHAR',lo='DATE',hi='DATE'))
    bind_ref(c,r,'needs9',r.json(pins['plan'])['outputs']['needs'])
    financial=r.json(ev['dependencies']['financial'])
    bind(c,'raw_panda',[r.file(v['file']) for v in financial['partitions']])
    c.execute("""CREATE TEMP TABLE possible_panda AS SELECT DISTINCT stock_code,announced_on::DATE pub,report_end::DATE part
        FROM raw_panda WHERE if_adjusted=0""")
    c.execute("""CREATE TEMP TABLE no_report9 AS WITH missing AS (
        SELECT DISTINCT g.stock_code,g.part AS signal_day FROM (SELECT * FROM needs9 WHERE term='main_disclosure') g)
        SELECT w.*,min(n.pub) next_public FROM missing w JOIN dated_reports n ON n.symbol=left(w.stock_code,6)
          AND n.pub>=w.signal_day AND w.signal_day-n.period BETWEEN 0 AND 250
        WHERE EXISTS(SELECT 1 FROM possible_public a WHERE a.code=w.stock_code AND a.pub>=w.signal_day)
          AND NOT EXISTS(SELECT 1 FROM unresolved_directory b WHERE b.symbol=left(w.stock_code,6)
                AND b.lo<w.signal_day AND b.hi>=w.signal_day-250)
          AND NOT EXISTS(SELECT 1 FROM possible_public a WHERE a.code=w.stock_code AND a.pub BETWEEN w.signal_day-250 AND w.signal_day-1
                AND (a.period IS NULL OR w.signal_day-a.period BETWEEN 0 AND 250))
          AND NOT EXISTS(SELECT 1 FROM dated_reports d WHERE d.symbol=n.symbol AND d.pub<w.signal_day
                AND w.signal_day-d.period BETWEEN 0 AND 250)
          AND NOT EXISTS(SELECT 1 FROM possible_panda p WHERE p.stock_code=w.stock_code AND p.pub<w.signal_day
                AND w.signal_day-p.part BETWEEN 0 AND 250)
        GROUP BY w.stock_code,w.signal_day""")
    c.execute("""CREATE TEMP TABLE guards9 AS SELECT security_id,part period,pub,scope_change wide FROM scope_events
        UNION SELECT security_id,review_period,pub,scope_change FROM scope_events
        UNION SELECT security_id,part,first_day,true FROM review WHERE initial_decision='two_accounting_bases'""")


def context(c):
    c.execute("""CREATE OR REPLACE TEMP TABLE replacement_reports AS SELECT g.ord,d.period,min(d.pub) pub,arg_min(d.member,d.pub) member,
        coalesce(cl.kind,t.kind,CASE WHEN s.kind IS NOT NULL THEN 'general_only' END) AS kind
        FROM gap8 g JOIN dated_reports d ON d.symbol=left(g.stock_code,6) AND d.pub<g.signal_day
          AND g.signal_day-d.period BETWEEN 0 AND 250
        LEFT JOIN old_classes cl ON cl.stock_code=g.stock_code AND cl.period=d.period
        LEFT JOIN templates t ON t.symbol=d.symbol AND t.period=d.period
        LEFT JOIN source_classes s ON s.sid=g.security_id AND s.part=d.period
        WHERE NOT g.timely AND (g.security_id=g.stock_code OR g.security_id='SZSE:300114' AND
            EXISTS(SELECT 1 FROM market9 m WHERE m.decision='verified_direct_cap_alias' AND
              (m.code=g.stock_code AND m.day=g.signal_day OR g.stock_code='302132.SZ' AND g.signal_day>=DATE '2025-02-17')))
          AND coalesce(cl.kind,t.kind,s.kind) IN ('general_only','bank','broker','insurance','diversified')
          AND (cl.kind IS NULL OR t.kind IS NULL OR cl.kind=t.kind)
        AND g.bp IS NULL AND g.ep IS NULL AND g.parent_roe_ttm IS NULL AND g.revenue_yoy IS NULL
        AND g.leverage IS NULL AND g.cash_profit IS NULL AND g.roa_ttm IS NULL
        AND NOT EXISTS(SELECT 1 FROM dated_reports newer WHERE newer.symbol=d.symbol AND newer.pub<g.signal_day AND newer.period>d.period)
        GROUP BY g.ord,d.period,cl.kind,t.kind,s.kind QUALIFY count(*) OVER(PARTITION BY g.ord)=1""")
    # A main-period change never carries values of the old period into the new row.
    roles={*ROLES,'parent_final','net_final','cash_net'}
    values=','.join(f'CASE WHEN d.ord IS NOT NULL THEN NULL ELSE g.{k} END AS {k}' for k in sorted(roles))
    c.execute(f"""CREATE OR REPLACE TEMP TABLE g AS SELECT g.* REPLACE({values},
        coalesce(g.cap,m.capital) AS cap,
        coalesce(d.period,g.report_period) AS report_period,coalesce(d.pub,g.first_disclosure) AS first_disclosure,
        coalesce(d.kind,g.kind) AS kind,coalesce(g.timely OR d.ord IS NOT NULL,false) AS timely,
        g.read_current OR d.ord IS NOT NULL AS read_current,
        CASE WHEN d.ord IS NOT NULL THEN d.kind='general_only' ELSE g.general END AS general,
        CASE WHEN d.ord IS NOT NULL THEN g.signal_day-d.period ELSE g.report_age_days END AS report_age_days),
        d.member new_clock,m.receipt cap_receipt,m.batch cap_batch,
        g.security_id source_id
        FROM gap8 g LEFT JOIN replacement_reports d USING(ord)
        LEFT JOIN market9 m ON m.code=g.stock_code AND m.day=g.signal_day""")


def slots():
    return ','.join(f"('{role}','{term}',{PERIODS[offset]}::DATE,{role} IS NULL)" for role,(term,offset) in ROLES.items())


def apply_amounts(c):
    # A financial issuer can disclose an ordinary operating-revenue line separately.
    # Require both amounts on the same dated consolidated carrier and both surviving evidence intervals.
    c.execute("""CREATE OR REPLACE TEMP TABLE ordinary_sector AS SELECT g.ord,x.part,x.prior_part,x.pub,x.sid,
        x.template,x.entity,x.current_amt,x.prior_amt FROM sector_pairs x JOIN g
        ON (g.source_id,g.kind,g.report_period)=(x.sid,x.template,x.part) AND g.timely AND NOT g.general
        JOIN proofs a ON (a.sid,a.part,a.term,a.template,a.entity,a.pub,a.amt)=
            (x.sid,x.part,'revenue',x.template,x.entity,x.pub,x.current_amt)
        JOIN proofs b ON (b.sid,b.part,b.term,b.template,b.entity,b.pub,b.amt)=
            (x.sid,x.prior_part,'revenue',x.template,x.entity,x.pub,x.prior_amt)
        WHERE x.pub<g.signal_day AND g.signal_day>=x.lo AND (x.cutoff IS NULL OR g.signal_day<=x.cutoff)
          AND (a.last_day IS NULL OR g.signal_day<=a.last_day) AND (b.last_day IS NULL OR g.signal_day<=b.last_day)
          AND (g.income IS NULL OR g.income::DECIMAL(32,2)=x.current_amt)
          AND (g.income_py IS NULL OR g.income_py::DECIMAL(32,2)=x.prior_amt)
          AND NOT EXISTS(SELECT 1 FROM guards9 z WHERE z.security_id=x.sid AND z.wide AND
                        z.period IN(x.part,x.prior_part) AND z.pub<g.signal_day)""")
    c.execute(f"""CREATE OR REPLACE TEMP TABLE selected AS SELECT g.ord,g.security_id,g.stock_code,g.trade_date,g.report_period,
        g.first_disclosure,g.signal_day,v.role,p.part,p.term,p.amt,p.pub,p.last_day,p.route,p.carrier,p.witness,p.received,p.template,p.entity
        FROM g CROSS JOIN LATERAL (VALUES {slots()}) v(role,term,part,needed)
        JOIN proofs p ON p.sid=g.source_id AND p.part=v.part AND p.term=v.term AND p.template=g.kind
          AND p.pub<g.signal_day AND (p.last_day IS NULL OR g.signal_day<=p.last_day)
        LEFT JOIN pieces k ON k.security_id=g.source_id AND k.period=g.report_period AND k.tick=g.h0_tick AND k.role=v.role
        WHERE v.needed AND g.timely AND (g.read_current OR g.new_clock IS NOT NULL OR g.general)
          AND g.report_period>=v.part AND NOT (month(g.report_period)=12 AND v.role IN ('parent4','net4','parent_fy','net_fy'))
          AND (g.kind='general_only' AND (k.role IS NULL OR k.compatible)
            OR p.entity IS NOT NULL AND k.compatible AND k.entity=p.entity AND k.kind=g.kind)
          AND (k.amount IS NULL OR abs(k.amount-p.amt)<.005 OR p.pub>k.pub)
          AND (k.route IS DISTINCT FROM 'same_day_amount_conflict' OR p.pub>=k.starts)
          AND (k.route IS DISTINCT FROM 'version_expired' OR p.pub+1>=k.starts)
          AND NOT EXISTS (SELECT 1 FROM guards9 z WHERE z.security_id=g.source_id AND z.period IN(g.report_period,p.part)
               AND z.pub<g.signal_day AND (z.wide OR p.term='parent_profit'))
          AND (v.role<>'net0' OR g.cash_net IS NULL OR g.cash_net=p.amt)
          AND p.route<>'printed_sector_ordinary_revenue'
          AND (g.security_id=g.stock_code OR g.new_clock IS NOT NULL)""")
    c.execute("""INSERT INTO selected SELECT g.ord,g.security_id,g.stock_code,g.trade_date,g.report_period,
        g.first_disclosure,g.signal_day,v.role,p.part,p.term,p.amt,p.pub,p.last_day,p.route,p.carrier,p.witness,
        p.received,p.template,p.entity FROM ordinary_sector x JOIN g USING(ord)
        CROSS JOIN LATERAL(VALUES ('income',x.part,x.current_amt,g.income),('income_py',x.prior_part,x.prior_amt,g.income_py))
            v(role,part,amt,previous)
        JOIN proofs p ON (p.sid,p.part,p.term,p.template,p.entity,p.pub,p.amt)=
            (x.sid,v.part,'revenue',x.template,x.entity,x.pub,v.amt)
        WHERE v.previous IS NULL AND NOT EXISTS(SELECT 1 FROM selected s WHERE s.ord=x.ord AND s.role=v.role)""")
    if c.sql('SELECT count(*)-count(DISTINCT(ord,role)) FROM selected').fetchall()[0][0]:
        raise ValueError('Overlapping proof intervals')
    piv=','.join(f"max(amt) FILTER(WHERE role='{k}')::DOUBLE AS {k}" for k in ROLES)
    rep=','.join(f'coalesce(g.{k},p.{k}) AS {k}' for k in ROLES)
    c.execute(f"""CREATE OR REPLACE TEMP TABLE amounts AS WITH p AS (SELECT ord,{piv} FROM selected GROUP BY 1)
        SELECT g.* REPLACE ({rep},coalesce(g.cash_net,p.net0) AS cash_net),p.ord IS NOT NULL evid
        FROM g LEFT JOIN p USING(ord)""")
    parent,net=[ttm_sql(k)[0].replace('month(period)','month(report_period)') for k in ('parent','net')]
    c.execute(f"""CREATE OR REPLACE TEMP TABLE money AS SELECT a.* REPLACE(
        coalesce(a.parent_final,CASE WHEN a.timely AND evid AND NOT a.parent_block THEN {parent} END) AS parent_final,
        coalesce(a.net_final,CASE WHEN a.timely AND evid THEN {net} END) AS net_final),
        a.parent_final IS NOT NULL AS verified_parent,a.net_final IS NOT NULL AS verified_net FROM amounts a""")
    c.execute("""CREATE OR REPLACE TEMP TABLE scope9 AS SELECT a.ord,
        month(a.report_period)=12 AND a.kind IN ('bank','broker','insurance','diversified') AND
        EXISTS(SELECT 1 FROM selected u WHERE u.ord=a.ord AND u.role='parent0' AND u.term='parent_profit'
            AND u.part=a.report_period AND u.entity IS NOT NULL AND u.template=a.kind) AS annual_parent,
        a.kind IN ('bank','broker','diversified') AND a.parent0 IS NOT NULL AND a.parent4>0 AND a.parent_fy IS NOT NULL
            AND abs((a.parent0-a.parent4)/a.parent4-h.F081301B::DOUBLE)<=.00000051 AND
            (SELECT count(DISTINCT k.role) FROM pieces k WHERE k.security_id=a.source_id AND k.period=a.report_period
                AND k.tick=a.h0_tick AND k.role IN ('parent0','parent4','parent_fy') AND k.compatible AND k.entity IS NOT NULL)=3
            AS interim_parent,
        a.kind='general_only' OR a.kind IN ('bank','broker','diversified') AND
        abs(a.parent_final/nullif((a.equity+a.equity_py)/2,0)-f.F053004C::DOUBLE)<=.00000051 AS parent_ok,
        a.kind='general_only' OR a.kind IN ('bank','broker','diversified') AND
        abs(a.net_final/nullif((a.assets+a.assets_py)/2,0)-f.F050204C::DOUBLE)<=.00000051
        AND abs((a.assets-a.assets_py)/nullif(abs(a.assets_py),0)-h.F080603A::DOUBLE)<=.00000051
        AND (month(a.report_period)=12 OR abs((a.net0-a.net4)/nullif(abs(a.net4),0)-h.F081004B::DOUBLE)<=.00000051) AS net_ok
        FROM money a LEFT JOIN returns5 f ON f.Stkcd=left(a.source_id,6) AND f.Accper::DATE=a.report_period
        LEFT JOIN growth8 h ON h.Stkcd=left(a.source_id,6) AND h.Accper::DATE=a.report_period""")
    # Financial cross-period amounts retain their old admission policy even if a single
    # component was recoverable. Signed source values remain available independently.
    c.execute(f"""CREATE OR REPLACE TEMP VIEW valued AS SELECT a.* REPLACE(
        CASE WHEN a.verified_parent OR z.annual_parent OR z.interim_parent OR z.parent_ok THEN a.parent_final END AS parent_final,
        CASE WHEN a.verified_net OR z.net_ok THEN a.net_final END AS net_final,
        coalesce(a.size,CASE WHEN a.cap>0 THEN ln(a.cap) END) AS size,
        coalesce(a.bp,CASE WHEN a.timely AND a.cap>0 THEN a.book/a.cap END) AS bp,
        coalesce(a.ep,CASE WHEN a.timely AND a.cap>0 AND NOT a.parent_block AND (a.verified_parent OR z.annual_parent OR z.interim_parent OR z.parent_ok)
            THEN a.parent_final/a.cap END) AS ep,
        coalesce(a.parent_roe_ttm,CASE WHEN a.timely AND NOT a.parent_block AND NOT a.equity_block AND z.parent_ok
          THEN {ratio('a.parent_final','a.equity','a.equity_py')} END) AS parent_roe_ttm,
        coalesce(a.roa_ttm,CASE WHEN a.timely AND z.net_ok THEN {ratio('a.net_final','a.assets','a.assets_py')} END) AS roa_ttm,
        coalesce(a.revenue_yoy,CASE WHEN a.timely AND (a.general OR EXISTS(SELECT 1 FROM ordinary_sector x WHERE x.ord=a.ord
            AND x.current_amt=a.income::DECIMAL(32,2) AND x.prior_amt=a.income_py::DECIMAL(32,2)))
            THEN (a.income-a.income_py)/nullif(abs(a.income_py),0) END) AS revenue_yoy,
        coalesce(a.leverage,CASE WHEN a.timely AND a.assets>0 AND a.liabilities>=0 THEN a.liabilities/a.assets END) AS leverage,
        coalesce(a.cash_profit,CASE WHEN a.timely AND (a.general OR a.kind IN ('bank','broker','insurance','diversified') AND a.evid)
          THEN a.ocf/nullif(abs(a.cash_net),0) END) AS cash_profit)
        FROM money a JOIN scope9 z USING(ord)""")


def why(key):
    time="WHEN NOT s.timely THEN s.clock_reason "
    formulas={
        'size':"WHEN s.cap IS NULL THEN 'zero_or_invalid_direct_market_cap' ",
        'bp':"WHEN s.cap IS NULL THEN 'zero_or_invalid_direct_market_cap' "+time+"WHEN s.equity IS NULL THEN 'dated_parent_equity_missing' ELSE 'ordinary_equity_scope_or_version' ",
        'ep':"WHEN s.cap IS NULL THEN 'zero_or_invalid_direct_market_cap' "+time+"WHEN s.parent_block THEN 'comparison_version_conflict' WHEN s.parent_final IS NULL THEN 'parent_ttm_incomplete' ",
        'parent_roe_ttm':time+"WHEN s.equity<=0 OR s.equity_py<=0 THEN 'nonpositive_equity' WHEN s.parent_block OR s.equity_block THEN 'comparison_version_conflict' WHEN s.parent_final IS NULL THEN 'parent_ttm_incomplete' WHEN s.equity IS NULL OR s.equity_py IS NULL THEN 'equity_endpoint_missing' ",
        'roa_ttm':time+"WHEN s.assets<=0 OR s.assets_py<=0 THEN 'nonpositive_assets' WHEN s.net_final IS NULL THEN 'consolidated_ttm_incomplete' WHEN s.assets IS NULL OR s.assets_py IS NULL THEN 'asset_endpoint_missing' ",
        'revenue_yoy':time+"WHEN NOT s.general THEN 'financial_template_income' WHEN s.income_py=0 THEN 'zero_revenue_base' WHEN s.income_py IS NULL THEN 'prior_revenue_missing' WHEN s.income IS NULL THEN 'current_revenue_missing' ",
        'cash_profit':time+"WHEN s.cash_net=0 THEN 'zero_profit' WHEN s.cash_net IS NULL THEN 'dated_consolidated_profit_missing' WHEN s.ocf IS NULL THEN 'dated_ocf_missing' ",
        'leverage':time+"WHEN s.assets<=0 THEN 'nonpositive_assets' WHEN s.liabilities<0 THEN 'negative_liabilities' WHEN s.assets IS NULL THEN 'dated_assets_missing' WHEN s.liabilities IS NULL THEN 'dated_liabilities_missing' "}
    return 'CASE '+formulas[key]+("" if key=='bp' else "ELSE 'version_scope_unresolved_v9' ")+'END'


def account_for_queue(c,r,queue_ref,dest):
    """Replay the original daily reasons, including holes inside seemingly continuous windows."""
    bind_ref(c,r,'month_needs',r.json(queue_ref)['outputs']['needs'])
    save(c,f"""WITH a AS (
        SELECT g.ord,g.security_id,g.stock_code,g.kind,g.report_period,g.first_disclosure,g.signal_day,
            g.price_volume_valid,g.mask,v.factor,v.term,v.part FROM gap8 g
        CROSS JOIN LATERAL (VALUES {issues_sql()}) v(factor,bit,term,part,needed)
        WHERE (g.mask & v.bit)<>0 AND v.needed), b AS (
        SELECT *,count_if(term<>'version_or_scope') OVER(PARTITION BY ord,factor) specific FROM a)
        SELECT b.security_id,b.stock_code,b.kind,b.report_period,b.first_disclosure,b.term,b.part,b.factor,b.mask,
            d.reason,d.disposition,min(b.signal_day) lo,max(b.signal_day) hi,count(*) n,
            count_if(b.price_volume_valid)::BIGINT eligible FROM b JOIN decisions9 d USING(ord,factor)
        WHERE b.term<>'version_or_scope' OR specific=0 GROUP BY ALL ORDER BY 1,4,6,7,8,9,10""",dest)
    c.read_parquet(str(dest)).create_view('accounted',replace=True)
    keys='security_id,stock_code,kind,report_period,first_disclosure,term,part,factor,mask'
    totals=f'SELECT {keys},min(lo) lo,max(hi) hi,sum(n) n,coalesce(sum(eligible),0) eligible FROM accounted GROUP BY ALL'
    expected=f'SELECT {keys},lo,hi,n,coalesce(eligible,0) eligible FROM month_needs'
    different=c.execute(f'SELECT count(*) FROM (({totals} EXCEPT {expected}) UNION ALL ({expected} EXCEPT {totals}))').fetchone()[0]
    if different:
        raise ValueError('Unaccounted field needs in frozen month')


def monthly(c,r,month,old_ref,queue_ref,out):
    previous=r.json(old_ref);orig=previous['outputs']
    for name in ('model_features','parent_amounts','ttm_fallbacks','financial_inputs'):
        c.read_parquet(str(r.file(orig[name])),file_row_number=True).create_view(name,replace=True)
    bind_ref(c,r,'gap8',r.json(queue_ref)['outputs']['context'])
    context(c)
    apply_amounts(c)
    paths={k:out/(k+'.parquet') for k in ('model_features','parent_amounts','financial_inputs','ttm_fallbacks',
        'component_use','amount_delta','gap_decisions','gap_days','queue_outcomes')}
    expr=','.join(f'coalesce(f.{col},s.{k}) AS {col}' for k,col in FEATURE_NAMES.items())
    save(c,f"""SELECT f.* EXCLUDE(file_row_number) REPLACE({expr},coalesce(f.loss_flag,
        CASE WHEN s.timely AND s.cash_net IS NOT NULL THEN s.cash_net<0 END) AS loss_flag)
        FROM model_features f LEFT JOIN valued s ON s.ord=f.file_row_number ORDER BY f.file_row_number""",paths['model_features'])
    updates=','.join(f'CASE WHEN s.new_clock IS NOT NULL AND b.report_period IS DISTINCT FROM s.report_period THEN s.{key} '
        f'ELSE coalesce(b.{col},CASE WHEN s.timely OR \'{key}\'=\'cap\' THEN s.{key} END) END AS {col}' for key,col in INPUTS.items())
    save(c,f"""SELECT b.* EXCLUDE(file_row_number) REPLACE({updates},
        CASE WHEN s.new_clock IS NULL THEN b.source_state_day ELSE s.first_disclosure+1 END AS source_state_day,
        coalesce(s.report_period,b.report_period) AS report_period,coalesce(s.first_disclosure,b.first_disclosure) AS first_disclosure,
        coalesce(s.report_age_days,b.report_age_days) AS report_age_days,coalesce(s.kind,b.kind) AS kind)
        FROM financial_inputs b LEFT JOIN valued s ON b.file_row_number=s.ord ORDER BY b.file_row_number""",paths['financial_inputs'])
    save(c,"""SELECT b.* EXCLUDE(file_row_number) REPLACE(coalesce(b.parent_profit_ttm_cny,s.parent_final) AS parent_profit_ttm_cny,
        CASE WHEN b.parent_profit_ttm_cny IS NULL AND s.parent_final IS NOT NULL THEN 'v9_dated_components' ELSE b.source END AS source,
        coalesce(b.recovered_numerator,false) OR (b.parent_profit_ttm_cny IS NULL AND s.parent_final IS NOT NULL) AS recovered_numerator,
        coalesce(s.report_period,b.report_period) AS report_period,coalesce(s.first_disclosure,b.first_disclosure) AS first_disclosure,
        coalesce(s.report_age_days,b.report_age_days) AS report_age_days,
        CASE WHEN s.new_clock IS NULL THEN b.base_tick ELSE s.first_disclosure+1 END AS base_tick,
        CASE WHEN s.new_clock IS NULL THEN b.v3_tick END AS v3_tick,
        CASE WHEN s.new_clock IS NULL THEN b.evidence_tick ELSE
           (SELECT max(u.pub)+1 FROM selected u WHERE u.ord=s.ord AND u.term='parent_profit') END AS evidence_tick)
        FROM parent_amounts b LEFT JOIN valued s
        ON s.ord=b.file_row_number ORDER BY b.file_row_number""",paths['parent_amounts'])
    x=[]
    c.read_parquet(str(paths['model_features']),file_row_number=True).create_view('result9',replace=True)
    for k in ('ep','parent_roe_ttm','roa_ttm'):
        col=FEATURE_NAMES[k]
        for attr in c.table('ttm_fallbacks').columns:
            if attr==k+'_with_fallback':x.append(f'coalesce(f.{col},b.{k}_back_value) AS {attr}')
            elif attr.startswith(k+'_'):x.append(f'CASE WHEN f.{col} IS NULL THEN b.{attr} END AS {attr}')
    save(c,f"""SELECT b.* EXCLUDE(file_row_number) REPLACE({','.join(x)},coalesce(v.report_period,b.report_period) AS report_period)
        FROM ttm_fallbacks b JOIN result9 f USING(file_row_number) LEFT JOIN valued v ON b.file_row_number=v.ord
        ORDER BY b.file_row_number""",paths['ttm_fallbacks'])
    save(c,'FROM selected ORDER BY ord,role',paths['component_use'])
    save(c,"""SELECT ord,security_id,stock_code,trade_date,signal_day,report_period,first_disclosure,kind,
        cap,cap_batch,cap_receipt,new_clock,book,parent0,parent4,parent_fy,net0,net4,net_fy,parent_final,net_final,
        assets,assets_py,equity,equity_py,income,income_py,ocf,cash_net,liabilities FROM valued
        WHERE evid OR cap_receipt IS NOT NULL OR new_clock IS NOT NULL ORDER BY ord""",paths['amount_delta'])
    reasons=','.join(f"('{k}',{BITS[k]},s.{k},{why(k)})" for k in FEATURE_NAMES)
    save(c,f"""WITH gaps AS (SELECT s.ord,s.security_id,s.stock_code,s.trade_date,s.report_period,s.first_disclosure,s.mask,s.price_volume_valid,
        v.factor,CASE WHEN isfinite(v.amt) THEN 'recovered' ELSE v.reason END reason,
        CASE WHEN isfinite(v.amt) THEN 'recovered'
             WHEN v.reason IN ('nonpositive_equity','nonpositive_assets','zero_revenue_base','zero_profit') THEN 'formula_undefined'
             WHEN v.reason IN ('financial_template_income') THEN 'scope_incomparable'
             WHEN NOT s.timely AND v.factor<>'size' AND nc.next_public IS NOT NULL THEN 'not_public'
             ELSE 'evidence_unresolved' END disposition
        FROM valued s LEFT JOIN no_report9 nc ON s.stock_code=nc.stock_code AND s.signal_day=nc.signal_day
        CROSS JOIN LATERAL (VALUES {reasons}) v(factor,bit,amt,reason)
        WHERE (s.mask & v.bit)<>0)
        SELECT g.* REPLACE(CASE WHEN disposition='evidence_unresolved' AND t.witness IS NOT NULL THEN 'external_source_blocked'
            ELSE disposition END AS disposition,
            CASE WHEN disposition='not_public' THEN 'no_published_report_within_window'
                WHEN disposition='evidence_unresolved' AND t.witness IS NOT NULL THEN 'external_'||reason ELSE reason END AS reason),
            t.witness AS blocked_document
        FROM gaps g LEFT JOIN LATERAL (SELECT CASE WHEN NOT bool_or(b.has_source) THEN min(b.witness) END witness
            FROM blocked_files b WHERE b.stock_code=g.stock_code
            AND b.report_period IS NOT DISTINCT FROM g.report_period AND g.trade_date::DATE BETWEEN b.lo AND b.hi AND
            b.term=CASE g.reason WHEN 'dated_parent_equity_missing' THEN 'parent_equity' WHEN 'ordinary_equity_scope_or_version' THEN 'ordinary_book'
                WHEN 'prior_revenue_missing' THEN 'revenue' WHEN 'current_revenue_missing' THEN 'revenue'
                WHEN 'dated_ocf_missing' THEN 'ocf' WHEN 'dated_assets_missing' THEN 'assets'
                WHEN 'dated_liabilities_missing' THEN 'liabilities' WHEN 'dated_consolidated_profit_missing' THEN 'profit' END
            AND b.part=CASE WHEN g.reason='prior_revenue_missing' THEN last_day(g.report_period-INTERVAL '1 year') ELSE g.report_period END
        ) t ON true ORDER BY g.ord,g.factor""",paths['gap_decisions'])
    c.read_parquet(str(paths['gap_decisions'])).create_view('decisions9',replace=True)
    account_for_queue(c,r,queue_ref,paths['queue_outcomes'])
    save(c,"""SELECT trade_date,factor,reason,disposition,count(*) n,count_if(price_volume_valid)::BIGINT eligible
        FROM decisions9 GROUP BY ALL ORDER BY ALL""",paths['gap_days'])
    coverage=[]
    if c.execute('SELECT count(*) FROM result9 a FULL JOIN model_features b USING(file_row_number) WHERE '
        '(a.security_id,a.stock_code,a.trade_date,a.price_volume_valid) IS DISTINCT FROM (b.security_id,b.stock_code,b.trade_date,b.price_volume_valid) OR '+
        ' OR '.join(f'(b.{col} IS NOT NULL AND a.{col} IS DISTINCT FROM b.{col})' for col in [*FEATURE_NAMES.values(),'loss_flag'])).fetchall()[0][0]:
        raise ValueError('V8 keys, ordering or nonmissing values changed')
    for pool,predicate in [('all','true'),('price_volume','a.price_volume_valid')]:
        cols=[]
        for factors in GROUPS.values():
            for alias in ('b','a'):
                cols.append('count_if('+' AND '.join(f'isfinite({alias}.{FEATURE_NAMES[k]})' for k in factors)+')')
        row=c.execute(f"SELECT count(*),{','.join(cols)} FROM result9 a JOIN model_features b USING(file_row_number) WHERE {predicate}").fetchall()[0]
        for i,f in enumerate(GROUPS):
            before,after=[n or 0 for n in row[1+2*i:3+2*i]]
            coverage.append(dict(pool=pool,factor=f,before=before,after=after,added=after-before,exited=0,net=after-before,denominator=row[0]))
    previous_counts={(a['pool'],a['factor']):a['after'] for a in previous['statistics']['coverage']}
    if any(x['before']!=previous_counts[x['pool'],x['factor']] for x in coverage):
        raise ValueError('Published V8 baseline count not reproduced')
    return paths,dict(rows=previous['statistics']['rows'],price_volume=previous['statistics']['price_volume'],coverage=coverage)


def build(settings,pins,*,local=False):
    r=PublicationReader(settings)
    base=r.json(read(V8)['panel']);q=r.json(pins['plan'])
    reference=pins['local' if local else 'evidence'];ev=r.json(reference)
    deps=dict(baseline=pins['baseline'],plan=pins['plan'],evidence=reference,market=pins['market'],
              engine=sha256(Path(__file__)),stage='local_audit' if local else 'complete')
    if not local:deps['directory']=pins['directory'];deps['filings']=pins['filings']
    if pins['baseline']!=read(V8)['panel'] or q['dependencies']['baseline']!=pins['baseline']:
        raise ValueError('Wrong V8 baseline')
    root=settings.mart/NAME/'panel'/fingerprint(deps)
    months={}
    with exclusive_file_lock(settings.state/(NAME+'-panel.lock')),duckdb.connect(config=CONNECT) as c:
        tables(c,r,pins,ev)
        for m,ref in sorted(base['months'].items()):
            qr=q['dependencies']['months'][m];dest=root/m
            checkpoint(settings,r,dest,dict(run=fingerprint(deps),month=m,previous=ref,queue=qr),
                       lambda out:monthly(c,r,m,ref,qr,out))
            months[m]=file_reference(settings,dest/'manifest.json')
        path=root/'manifest.json'
        body=dict(kind=NAME,dependencies=deps,months=months)
        if not path.exists():json_new(path,body)
        if read(path)!=body:raise ValueError('V9 release manifest conflict')
    return file_reference(settings,path)

