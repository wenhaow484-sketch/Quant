"""Joint dated statement evidence for V9. Rounded FI figures corroborate but never supply amounts."""
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_queue import CONNECT, NAME, read, bind_ref
from .ml_disclosure_queue import RELEASE as V8, V4, V7
from .ml_coverage_queue import V5
from .ml_disclosure_evidence import start as source_tables
from .ml_finance_history import SECTORS, label_matches
from .ml_disclosure_filings import period_end
from .ml_disclosure_evidence import public_rows
from .ml_complete_opening_roles import opening_comparisons, build_opening_policy
from .published_experiments import PublicationReader
from .style_cap_panel import PINS as CAP
from .style_coverage_sources import TERMS, bind
from .style_panel import save

FIELD={term:value[0] for term,value in TERMS.items()}


def proposals(c,r,pins,*,printed=False):
    base=read(V8)
    # Source tables, DES checks, version and currency-scale controls are shared with V8.
    source_tables(c,r,base)
    c.fetchall()
    bind_ref(c,r,'q',r.json(pins['plan'])['outputs']['needs'])
    c.execute("""CREATE OR REPLACE TEMP TABLE need AS SELECT security_id,part,min(lo) lo,max(hi) hi FROM q
        WHERE term NOT IN ('main_disclosure','market_cap','version_or_scope') GROUP BY 1,2""")
    c.execute("""CREATE OR REPLACE TEMP TABLE ps AS SELECT p.*,report_end::DATE part,announced_on::DATE pub,
        count(*) OVER(PARTITION BY security_id,report_end,announced_on) copies FROM raw_panda p
        WHERE EXISTS(SELECT 1 FROM need n WHERE n.security_id=p.security_id)""")
    c.execute('DROP TABLE proposed')
    c.execute("""CREATE TEMP TABLE candidates(sid VARCHAR,part DATE,term VARCHAR,pub DATE,amt DECIMAL(32,2),
        carrier DATE,template VARCHAR,entity VARCHAR,route VARCHAR,witness VARCHAR,received VARCHAR,
        cutoff DATE)""")
    hist=r.json(read(V4)['history']);lib=r.json(hist['dependencies']['catalog']);wide=r.json(lib['dependencies']['wide'])
    defs={x['id']:x for x in r.json(lib['outputs']['fields'])}
    for term,(field,t,k) in TERMS.items():
        if defs['csmar.'+t+'.'+k]['unit']!='元':
            raise ValueError('Amount unit changed '+term)
    definition=defs['csmar.FI_T8.F081603B']
    if definition['name']!='营业收入增长率C' or 'ABS营业收入上年同期金额' not in next(iter(definition['source_definitions'].values()))['definition']:
        raise ValueError('Unexpected revenue comparator formula')
    for t in ['FS_Comscfd','FS_Comscfi','FI_T6']:
        bind(c,t,[r.file(p['parquet']) for p in wide['parts'][t].values()])
    bind_ref(c,r,'books',r.json(read(CAP)['sources'])['outputs']['statements'])
    bind_ref(c,r,'v8proof',r.json(base['evidence'])['outputs']['proofs'])
    c.execute("""CREATE TEMP TABLE target AS SELECT security_id sid,part,term,min(lo) lo,max(hi) hi
        FROM q WHERE term NOT IN ('main_disclosure','market_cap','version_or_scope') GROUP BY 1,2,3""")
    if pins.get('directory'):
        register_disclosures(c,r,pins,printed)
    c.execute("""CREATE TEMP VIEW flows AS SELECT * FROM FS_Comscfd WHERE Typrep='A'
        QUALIFY count(*) OVER(PARTITION BY Stkcd,Accper)=1""")
    c.execute("""CREATE TEMP TABLE mapping9 AS SELECT * FROM (VALUES """+
              ','.join(f"('{t}','{f}','{tab}','{key}')" for t,(f,tab,key) in TERMS.items())+
              ",('ordinary_book','parent_equity','FS_Combas','A003112000')) x(term,field,table_id,code)")
    # Re-adjudicate both suspect periods and carrier anchors using actual financial inputs.
    # Include both ordinary first-publication packages and comparative packages. Equal timestamps
    # with competing rows never select a winner by storage order.
    c.execute("""CREATE TEMP TABLE cur AS SELECT p.* FROM clean p JOIN dates d ON d.symbol=left(p.security_id,6)
        AND d.period=p.part AND d.pub=p.pub WHERE p.if_adjusted=0""")
    c.execute("""CREATE TEMP VIEW cash_fi AS SELECT * FROM FI_T6 WHERE Typrep='A' AND Source='1'
        QUALIFY count(*) OVER(PARTITION BY Stkcd,Accper)=1""")
    c.execute("""INSERT INTO candidates SELECT t.sid,t.part,'ocf',n.pub,p.operating_cashflow,t.part,'general_only',NULL,
        'ipo_cash_coverage_ratio',concat_ws('|',n.member,p.version_id,i.src_member||'@'||i.src_start::VARCHAR),
        p.retrieved_at,NULL FROM target t JOIN main_dates n ON n.symbol=left(t.sid,6) AND n.period=t.part AND n.pub<t.hi
        JOIN clean p ON p.security_id=t.sid AND p.part=t.part AND p.pub=n.pub AND p.if_adjusted=0
        JOIN cash_fi i ON i.Stkcd=n.symbol AND i.Accper::DATE=n.period WHERE t.term='ocf' AND starts_with(n.member,'IPO|')
        AND p.net_profit>0 AND rounded_match(p.operating_cashflow/p.net_profit,i.F060101B::DOUBLE)
        AND p.revenue>0 AND rounded_match(p.cash_from_sales/p.revenue,i.F060201B::DOUBLE)""")
    c.execute("""INSERT INTO candidates SELECT t.sid,t.part,x.term,n.pub,x.amt,t.part,'general_only',NULL,
        'verified_offering_package',concat_ws('|',n.member,p.version_id),p.retrieved_at,NULL
        FROM target t JOIN main_dates n ON n.symbol=left(t.sid,6) AND n.period=t.part AND n.pub<t.hi
        JOIN clean p ON p.security_id=t.sid AND p.part=t.part AND p.pub=n.pub AND p.if_adjusted=0
        CROSS JOIN LATERAL (VALUES ('profit',p.net_profit),('parent_profit',p.parent_profit),('parent_equity',p.parent_equity),
            ('assets',p.total_assets),('liabilities',p.total_liabilities),('revenue',p.revenue)) x(term,amt)
        WHERE t.term=x.term AND starts_with(n.member,'IPO|') AND x.amt IS NOT NULL""")
    alias_snapshot(c,r,pins)
    select_parts=[]
    for term,(field,tab,code) in TERMS.items():
        alias={'FS_Combas':'bal','FS_Comins':'ins','FS_Comscfd':'flows'}[tab]
        # Tie the supplier scope to two independent native lines in the same consolidated package.
        match=("p.total_liabilities=b.A002000000::DECIMAL(32,2) AND p.total_assets=b.A001000000::DECIMAL(32,2)"
               if tab=='FS_Combas' else
               "p.revenue=i.B001101000::DECIMAL(32,2) AND p.pretax_profit=i.B001000000::DECIMAL(32,2)")
        select_parts.append(f"""SELECT t.sid,t.part,'{term}' term,p.pub,p.{field}::DECIMAL(32,2) amt,t.part carrier,
            'general_only' AS template,NULL::VARCHAR AS entity,'two_source_current' AS route,
            concat_ws('|',p.version_id,d.member,n.src_member||'@'||n.src_start::VARCHAR) witness,p.retrieved_at::VARCHAR received,
            NULL::DATE cutoff FROM target t JOIN cur p ON (p.security_id,p.part)=(t.sid,t.part) AND p.pub<t.hi
            JOIN dates d ON d.symbol=left(t.sid,6) AND d.period=t.part AND d.pub=p.pub
            JOIN {alias} n ON n.Stkcd=d.symbol AND n.Accper::DATE=t.part AND n.{code}::DECIMAL(32,2)=p.{field}::DECIMAL(32,2)
            LEFT JOIN bal b ON b.Stkcd=d.symbol AND b.Accper::DATE=t.part
            LEFT JOIN ins i ON i.Stkcd=d.symbol AND i.Accper::DATE=t.part
            WHERE t.term='{term}' AND ({match})""")
    c.execute('INSERT INTO candidates '+' UNION ALL '.join(select_parts))
    c.execute("""INSERT INTO candidates SELECT t.sid,t.part,x.term,d.pub,x.base,d.period,'general_only',NULL,
        'dated_comparative_growth',concat_ws('|',prev.version_id,now.version_id,d.member,
          i.src_member||'@'||i.src_start::VARCHAR,g.src_member||'@'||g.src_start::VARCHAR),prev.retrieved_at,NULL
        FROM target t JOIN dates d ON d.symbol=left(t.sid,6) AND d.period=last_day(t.part+INTERVAL '1 year') AND d.pub<t.hi
        JOIN clean prev ON (prev.security_id,prev.part,prev.pub)=(t.sid,t.part,d.pub) AND prev.if_adjusted=1
        JOIN cur now ON (now.security_id,now.part,now.pub)=(t.sid,d.period,d.pub)
        JOIN ins i ON i.Stkcd=d.symbol AND i.Accper::DATE=d.period
        JOIN growth g ON g.Stkcd=d.symbol AND g.Accper::DATE=d.period AND g.Source='0'
        CROSS JOIN LATERAL (VALUES ('revenue',now.revenue,prev.revenue,i.B001101000::DECIMAL(32,2),g.F081603B::DOUBLE),
            ('profit',now.net_profit,prev.net_profit,i.B002000000::DECIMAL(32,2),g.F081004B::DOUBLE),
            ('parent_profit',now.parent_profit,prev.parent_profit,i.B002000101::DECIMAL(32,2),
             CASE WHEN prev.parent_profit>0 THEN g.F081301B::DOUBLE END)) x(term,current_amt,base,native_amt,reported)
        WHERE t.term=x.term AND abs(x.current_amt-x.native_amt)<0.005 AND x.base<>0
        AND rounded_match((x.current_amt-x.base)/abs(x.base),x.reported)""")
    # Changes to a single FS row do not invalidate its other fields automatically. Pair the
    # specific current columns with both suppliers and resolve later disclosure boundaries separately.
    c.execute("""INSERT INTO candidates SELECT t.sid,t.part,'ordinary_book',p.pub,
        CASE WHEN b.instruments IS NULL THEN b.displayed_ordinary ELSE b.parent-b.instruments END,
        t.part,'general_only',NULL,'equity_bridge',
        concat_ws('|',p.version_id,b.a_member||'@'||b.a_offset::VARCHAR),p.retrieved_at,NULL
        FROM target t JOIN books b ON b.symbol=left(t.sid,6) AND b.period=t.part
        JOIN cur p ON (p.security_id,p.part,p.pub)=(t.sid,t.part,b.disclosed)
        WHERE t.term='ordinary_book' AND b.disclosed<t.hi AND NOT b.conflicting_parent_row
        AND b.parent IS NOT NULL AND b.capital IS NOT NULL AND abs(b.parent-p.parent_equity)<.005
        AND abs(b.assets-p.total_assets)<.005 AND abs(b.liabilities-p.total_liabilities)<.005
        AND abs(b.assets-b.liabilities-p.total_equity)<=.01
        AND abs(b.parent-coalesce(b.instruments,0)-b.displayed_ordinary)<.005
        AND ((b.instruments IS NULL AND b.children_blank_or_zero AND NOT b.stated_preferred AND b.a_reconciled)
             OR (b.instruments>=0 AND coalesce(b.preferred,0)+coalesce(b.perpetual,0)+coalesce(b.other_child,0)<=b.instruments))""")
    # The older signed field and balance/IPO proofs remain usable within their actual intervals.
    c.execute("""INSERT INTO candidates SELECT t.sid,t.part,t.term,p.pub,p.amt,t.part,'general_only',NULL,
            'v8_interval',concat_ws('|',p.witness,p.version_id),p.received,p.last_signal_day
        FROM target t JOIN v8proof p ON (t.sid,t.part,t.term)=(p.security_id,p.part,p.term) AND p.pub<t.hi
        UNION ALL SELECT t.sid,t.part,t.term,p.pub,p.amt,t.part,'general_only',NULL,'v7_interval',
            concat_ws('|',p.member,p.locator,p.witness),p.received_at::VARCHAR,p.last_signal_day
        FROM target t JOIN v7proof p ON (t.sid,t.part,t.term)=(p.security_id,p.part,p.term) AND p.pub<t.hi""")
    sector=[]
    for kind,prefix in SECTORS.items():
        for suffix in ('bas','ins','scfd','scfi'):
            table=prefix+suffix
            bind(c,table,[r.file(x['parquet']) for x in wide['parts'][table].values()])
        for term,(field,tab,code) in TERMS.items():
            if term=='revenue':
                continue
            table=prefix+tab.removeprefix('FS_Com')
            if code not in c.table(table).columns or defs['csmar.'+table+'.'+code]['unit']!='元':
                continue
            check=''
            if term=='ocf':
                other=prefix+'scfi'
                other_code='D000100000'
                if other_code in c.table(other).columns and defs['csmar.'+other+'.'+other_code]['unit']=='元':
                    check=f"""AND NOT EXISTS(SELECT 1 FROM {other} z WHERE z.Stkcd=n.Stkcd AND z.EndDate=n.EndDate
                         AND z.InstitutionID=n.InstitutionID AND z.Typrep='A' AND z.{other_code} IS NOT NULL
                         AND z.{other_code}::DECIMAL(32,2)<>n.{code}::DECIMAL(32,2))"""
            sector.append(f"""SELECT t.sid,t.part,t.term,d.pub,p.{field},t.part,'{kind}',n.InstitutionID,
                'financial_statement',concat_ws('|',d.member,n.src_member||'@'||n.src_start::VARCHAR,p.version_id),p.retrieved_at,NULL
                FROM target t JOIN dates d ON d.symbol=left(t.sid,6) AND d.period=t.part AND d.pub<t.hi
                JOIN {table} n ON n.Stkcd=d.symbol AND n.EndDate::DATE=t.part AND n.Typrep='A'
                JOIN ps p ON p.stock_code=t.sid AND p.security_id=t.sid AND p.part=t.part AND p.pub=d.pub
                  AND p.if_adjusted=0 AND p.copies=1 AND p.balance_check='pass' AND p.{field}::DECIMAL(32,2)=n.{code}::DECIMAL(32,2)
                WHERE t.term='{term}' AND nullif(n.InstitutionID,'') IS NOT NULL AND
                  p.reported_unit IN ('元','unspecified_by_supplier') AND p.reported_currency IN ('CNY','unspecified_by_supplier')
                  AND p.accounting_standard IN ('PRC_CAS','unspecified_by_supplier') AND
                  (n.IfCorrect='0' AND nullif(n.DeclareDate,'') IS NULL OR n.DeclareDate=d.pub::VARCHAR)
                  {check} QUALIFY count(*) OVER(PARTITION BY t.sid,t.part,t.term,d.pub)=1""")
    c.execute('INSERT INTO candidates '+' UNION ALL '.join(sector))
    cross_statements(c,r,wide,defs)
    c.execute("""INSERT INTO candidates WITH dated AS (
        SELECT f.*,lead(starts) OVER(PARTITION BY security_id,part,term ORDER BY starts)-1 cutoff FROM facts f)
        SELECT t.sid,t.part,t.term,f.pub,f.amount,t.part,'general_only',NULL,'v4_dated_statement',
        concat_ws('|',f.route,f.member||'@'||coalesce(f.locator,''),f.witness),NULL,f.cutoff
        FROM target t JOIN dated f ON (f.security_id,f.part,f.term)=(t.sid,t.part,t.term)
        WHERE f.amount IS NOT NULL AND f.starts=f.pub+1 AND f.pub<t.hi AND (f.cutoff IS NULL OR f.cutoff>=t.lo)
          AND f.route IN ('csmar_clean_statement','csmar_closed_correction_chain','csmar_published_terminal','verified_restatement')
          AND nullif(f.member,'') IS NOT NULL""")
    # Other domestic reports with the same balance template and explicit data source.
    c.execute("""INSERT INTO candidates SELECT t.sid,t.part,t.term,z.disclosure_date::DATE,z.amount_cny,
        t.part,'general_only',NULL,'retained_printed',concat_ws('@',z.document_sha256,z.pdf_page::VARCHAR),
        z.pdf_received_at::VARCHAR,NULL FROM printed z JOIN mapping9 m ON z.field=m.field
        JOIN target t ON t.sid=z.stock_code AND t.term=m.term AND z.report_period=year(t.part)::VARCHAR||'q'||quarter(t.part)::VARCHAR
        WHERE t.term<>'ordinary_book' AND z.scope='consolidated' AND z.currency='CNY' AND z.accounting_standard='PRC_CAS'
        AND z.issuer_check IN ('labelled_stock_code','prior_confirmed_cover_name')
        AND z.reason IN ('matched','official_filing_without_supplier_row') AND NOT coalesce(z.independent_conflict,false)
        AND nullif(z.evidence_issue,'') IS NULL AND z.disclosure_date::DATE<t.hi AND z.original_unit='元'
        AND (z."column"='current' OR z.period_basis='ytd')""")


def register_disclosures(c,r,pins,printed):
    """New main reports generate new component targets, including the IPO comparative years."""
    from .financial_filing_campaign import date_evidence
    from .ml_coverage_queue import ROLES,PERIODS
    inventory=r.json(r.json(pins['directory'])['outputs']['directory'])['documents']
    regular=[(x['symbol'],period_end(x['quarter']),x['announced_on'],x['url']) for x in inventory
             if x.get('kind')=='report' and x.get('quarter') and date_evidence(x)
             and not any(s in x['title'] for s in ('摘要','英文','正文'))]
    corrections=[(x['symbol'],period_end(x['quarter']),x['announced_on']) for x in inventory
                 if x.get('quarter') and date_evidence(x) and x.get('kind') in ('corrected_report','correction_notice')]
    public_rows(c,regular,'new_regular',dict(sid='VARCHAR',part='DATE',pub='DATE',witness='VARCHAR'))
    public_rows(c,corrections,'new_revisions',dict(sid='VARCHAR',part='DATE',pub='DATE'))
    c.execute("""INSERT INTO dates SELECT left(d.sid,6),d.part,min(d.pub),min(d.witness) FROM new_regular d
        ANTI JOIN dates o ON o.symbol=left(d.sid,6) AND o.period=d.part GROUP BY d.sid,d.part HAVING count(DISTINCT d.pub)=1""")
    c.execute("""CREATE TEMP TABLE main_dates AS SELECT symbol,period,pub,member FROM dates""")
    # A prospectus itself is a disclosure carrier. Pair its official date with the actual
    # IPO-source statement package; several older periods can have the same public date.
    offerrows=[(v['symbol'],v['announced_on'],v['url']) for v in inventory
        if v.get('offering') in ('formal_issuance','published_prospectus_intent') and date_evidence(v)]
    public_rows(c,offerrows,'all_offers',dict(sid='VARCHAR',pub='DATE',url='VARCHAR'))
    c.execute("""INSERT INTO main_dates WITH snapshots AS (
        SELECT p.*,count(*) OVER(PARTITION BY security_id,report_end,announced_on) copies FROM raw_panda p
        SEMI JOIN all_offers o ON o.sid=p.stock_code AND o.pub=p.announced_on::DATE)
        SELECT left(s.security_id,6),s.report_end::DATE,o.pub,min(concat_ws('|','IPO',o.url,s.version_id,
            l.src_member||'@'||l.src_start::VARCHAR,f.src_member||'@'||f.src_start::VARCHAR))
        FROM snapshots s JOIN all_offers o ON o.sid=s.security_id AND o.pub=s.announced_on::DATE
        JOIN liquid l ON l.Stkcd=left(o.sid,6) AND l.Accper::DATE=s.report_end AND l.Source='1'
        JOIN return_ratios f ON (f.Stkcd,f.Accper,f.Source)=(l.Stkcd,l.Accper,l.Source)
        WHERE s.security_id=s.stock_code AND s.copies=1 AND s.if_adjusted=0 AND s.balance_check='pass'
        AND s.reported_currency IN ('CNY','unspecified_by_supplier') AND s.reported_unit IN ('元','unspecified_by_supplier')
        AND s.accounting_standard IN ('PRC_CAS','unspecified_by_supplier') AND s.total_assets>0 AND s.parent_equity>0
        AND s.report_end::DATE<=o.pub AND s.revenue>0 AND s.net_profit<>0 AND s.parent_profit<>0
        AND abs(s.total_assets-s.total_liabilities-s.total_equity)<=.02
        AND abs(s.current_assets-s.current_liabilities-l.F010601A::DOUBLE)<.011 AND abs(l.F010601A::DOUBLE)>1
        AND rounded_match(s.current_assets/nullif(s.current_liabilities,0),l.F010101A::DOUBLE)
        AND rounded_match(s.total_liabilities/s.total_assets,l.F011201A::DOUBLE)
        AND rounded_match(s.parent_profit/s.parent_equity,f.F053001B::DOUBLE)
        AND rounded_match(s.net_profit/s.revenue,f.F051501B::DOUBLE) AND rounded_match(s.net_profit/s.total_assets,f.F050201B::DOUBLE)
        GROUP BY 1,2,3""")
    if printed:
        src=r.json(pins['filings'])['outputs']
        bind_ref(c,r,'printed9',src['cells'])
        c.execute("""INSERT INTO main_dates SELECT left(sid,6),carrier,pub,min(witness) FROM printed9
            WHERE route='printed_dated_annex' AND part=carrier AND carrier<=pub GROUP BY sid,carrier,pub
            HAVING count(DISTINCT term) FILTER(WHERE term IN ('profit','parent_profit','revenue'))>=2
            AND count(DISTINCT term) FILTER(WHERE term IN ('assets','liabilities','parent_equity'))>=2""")
        # Same-document field provenance remains attached through the original carrier day.
        # A changed ordinary-book bridge requires a new independently identified nonordinary balance.
        c.execute("""INSERT INTO new_revisions SELECT DISTINCT sid,part,pub FROM printed9
            WHERE route='printed_correction_after'""")
    # Use the actual first eligible main report and the latest disclosed eligible period at every signal.
    expr=','.join(f"('{term}',{PERIODS[offset]}::DATE)" for term,offset in sorted(set(ROLES.values())))
    c.execute(f"""CREATE TEMP TABLE main_needs AS WITH windows AS (
        SELECT DISTINCT stock_code,part AS signal_day FROM q WHERE term='main_disclosure'), possible AS (
        SELECT w.*,d.period AS report_period,d.pub FROM windows w JOIN main_dates d ON d.symbol=left(w.stock_code,6)
        AND d.pub<w.signal_day AND w.signal_day-d.period BETWEEN 0 AND 250
        QUALIFY dense_rank() OVER(PARTITION BY stock_code,signal_day ORDER BY d.period DESC)=1)
        SELECT stock_code sid,v.part,v.term,min(signal_day) lo,max(signal_day) hi FROM possible
        CROSS JOIN LATERAL(VALUES {expr}) v(term,part) GROUP BY 1,2,3""")
    c.execute("""CREATE OR REPLACE TEMP TABLE target AS SELECT sid,part,term,min(lo) lo,max(hi) hi
        FROM (SELECT * FROM target UNION ALL SELECT * FROM main_needs) GROUP BY 1,2,3""")
    c.execute("""CREATE OR REPLACE TEMP TABLE ps AS SELECT p.*,report_end::DATE part,announced_on::DATE pub,
        count(*) OVER(PARTITION BY security_id,report_end,announced_on) copies FROM raw_panda p
        WHERE p.security_id='SZSE:300114' OR EXISTS(SELECT 1 FROM target n WHERE n.sid=p.security_id)""")


def cross_statements(c,r,wide,defs):
    """Use exact independent amounts, including the indirect cash-flow reconciliation and the signed equity roll-forward."""
    bind(c,'rollforward',[r.file(p['parquet']) for p in wide['parts']['FN_FN046'].values()])
    c.create_function('v9_subject_matches',label_matches)
    if defs['csmar.FS_Comscfi.D000101000']['name']!='净利润' or defs['csmar.FS_Comscfi.D000101000']['unit']!='元':
        raise ValueError('Unexpected indirect cash-flow profit definition')
    c.execute("""CREATE TEMP VIEW indirect AS SELECT * FROM FS_Comscfi WHERE Typrep='A'
        QUALIFY count(*) OVER(PARTITION BY Stkcd,Accper)=1""")
    c.execute("""INSERT INTO candidates SELECT t.sid,t.part,t.term,d.pub,x.amount,t.part,'general_only',NULL,
        'cash_reconciliation',concat_ws('|',p.version_id,d.member,i.src_member||'@'||i.src_start::VARCHAR),p.retrieved_at,NULL
        FROM target t JOIN dates d ON d.symbol=left(t.sid,6) AND d.period=t.part AND d.pub<t.hi
        JOIN cur p ON (p.security_id,p.part,p.pub)=(t.sid,t.part,d.pub)
        JOIN indirect i ON i.Stkcd=d.symbol AND i.Accper::DATE=t.part
        CROSS JOIN LATERAL (VALUES ('profit',p.net_profit,i.D000101000::DECIMAL(32,2)),
            ('ocf',p.operating_cashflow,i.D000100000::DECIMAL(32,2))) x(term,amount,independent)
        WHERE x.term=t.term AND x.amount=x.independent AND
          p.operating_cashflow=i.D000100000::DECIMAL(32,2) AND p.net_profit=i.D000101000::DECIMAL(32,2)
          AND p.total_assets>0 AND abs(p.total_assets-p.total_liabilities-p.total_equity)<.02""")
    # FN046 records the consolidated equity movement by column. Validate the column and unit
    # for each observation against *both* its exact profit and closing balance in the dated package.
    c.execute("""INSERT INTO candidates WITH roll AS (
        SELECT * FROM rollforward WHERE Typrep='A' AND DataSources='0' AND SubjectCode IN ('11','15')
        QUALIFY count(*) OVER(PARTITION BY Stkcd,Accper,SubjectCode)=1)
        SELECT t.sid,t.part,x.term,d.pub,x.amt,t.part,'general_only',NULL,'equity_rollforward',
        concat_ws('|',p.version_id,d.member,e.src_member||'@'||e.src_start::VARCHAR),p.retrieved_at,NULL
        FROM target t JOIN dates d ON d.symbol=left(t.sid,6) AND d.period=t.part AND d.pub<t.hi
        JOIN cur p ON (p.security_id,p.part,p.pub)=(t.sid,t.part,d.pub)
        JOIN roll e ON e.Stkcd=d.symbol AND e.Accper::DATE=t.part
        CROSS JOIN LATERAL (VALUES ('profit','15','所有者权益合计',p.net_profit,p.total_equity),
          ('parent_profit','11','归属于母公司所有者权益',p.parent_profit,p.parent_equity)) x(term,code,label,amt,equity)
        WHERE t.term=x.term AND e.SubjectCode=x.code AND e.SubjectName=x.label
          AND e.Fn04607::DECIMAL(32,2)=x.amt AND e.Fn04643::DECIMAL(32,2)=x.equity
          AND x.equity<>0 AND abs(p.total_assets-p.total_liabilities-p.total_equity)<.02""")
    # CSMAR's printed before/after figures may corroborate an archived first-disclosure
    # package. The before amount is admitted only with that earlier dated version.
    c.execute("""INSERT INTO candidates WITH paired AS (
        SELECT t.sid,t.part,t.term,d.pub,p.version_id,p.retrieved_at,d.member,e.src_member,e.src_start,
            e.event_day::DATE change_day,e.before_yuan,e.after_yuan,m.field,
            CASE t.term WHEN 'parent_profit' THEN p.parent_profit WHEN 'profit' THEN p.net_profit
              WHEN 'revenue' THEN p.revenue WHEN 'ocf' THEN p.operating_cashflow WHEN 'assets' THEN p.total_assets
              WHEN 'liabilities' THEN p.total_liabilities WHEN 'parent_equity' THEN p.parent_equity END original
        FROM target t JOIN mapping9 m ON m.term=t.term AND t.term<>'ordinary_book'
        JOIN dates d ON d.symbol=left(t.sid,6) AND d.period=t.part AND d.pub<t.hi
        JOIN cur p ON (p.security_id,p.part,p.pub)=(t.sid,t.part,d.pub)
        JOIN events e ON e.security_id=t.sid AND e.stated_period=t.part AND e.original_notice_day=d.pub
            AND e.event_day>d.pub AND e.state_role='A' AND e.AccountingSubjectCode=m.code
            AND e.ReportObject=CASE m.table_id WHEN 'FS_Combas' THEN '1' WHEN 'FS_Comins' THEN '2' ELSE '3' END
            AND e.CorrectionDescription='1' AND e.SubjectType IN ('1','2') AND e.link_status IN ('matched_composite','matched_id')
            AND e.amount_status='exact' AND e.before_yuan+e.adjustment_yuan=e.after_yuan
        WHERE abs(p.total_assets-p.total_liabilities-p.total_equity)<=.02 AND
          (v9_subject_matches(t.term,e.AccountingSubject) OR t.term='parent_profit' AND
            regexp_matches(e.AccountingSubject,'归属.*(母公司|上市公司股东).*净利润|归母净利润')
            AND NOT regexp_matches(e.AccountingSubject,'扣除|普通股|每股|综合收益|扣非')))
        SELECT a.sid,a.part,a.term,a.pub,a.original,a.part,'general_only',NULL,'original_and_dated_correction',
            concat_ws('|',a.member,a.version_id,a.src_member||'@'||a.src_start::VARCHAR,p.version_id),a.retrieved_at,a.change_day
        FROM paired a JOIN clean p ON p.security_id=a.sid AND p.part=a.part AND p.pub=a.change_day
        WHERE a.original=a.before_yuan AND a.after_yuan=
            CASE a.term WHEN 'parent_profit' THEN p.parent_profit WHEN 'profit' THEN p.net_profit
              WHEN 'revenue' THEN p.revenue WHEN 'ocf' THEN p.operating_cashflow WHEN 'assets' THEN p.total_assets
              WHEN 'liabilities' THEN p.total_liabilities WHEN 'parent_equity' THEN p.parent_equity END""")


def alias_snapshot(c,r,pins):
    """Use the verified code transition to recover dated filings under their historical code."""
    from .identity_alias import OLD,ALIAS,EFFECTIVE
    bind_ref(c,r,'alias_market',r.json(pins['market'])['outputs']['market'])
    # The same stable ID appears twice in PandaData. Compare each field of BOTH packages;
    # do not select a row from the duplicate group by storage order.
    cols=','.join('min('+f+') AS '+f for f in FIELD.values())
    same=' AND '.join('count('+f+')=2 AND min('+f+')=max('+f+')' for f in ('total_assets','total_liabilities','pretax_profit','revenue'))
    c.execute(f"""CREATE TEMP VIEW same_issuer AS SELECT security_id,part,pub,{cols},
        min(version_id)||'|'||max(version_id) editions,max(retrieved_at) received
        FROM ps WHERE security_id='SZSE:300114' AND stock_code IN ('{OLD}','{ALIAS}') AND if_adjusted=0
        AND balance_check='pass' AND reported_currency IN ('CNY','unspecified_by_supplier') AND reported_unit IN ('元','unspecified_by_supplier')
        AND accounting_standard IN ('PRC_CAS','unspecified_by_supplier') GROUP BY security_id,part,pub
        HAVING count(*)=2 AND count(DISTINCT stock_code)=2 AND {same}""")
    for term,(field,tab,code) in TERMS.items():
        alias={'FS_Combas':'bal','FS_Comins':'ins','FS_Comscfd':'flows'}[tab]
        c.execute(f"""INSERT INTO candidates SELECT p.security_id,p.part,'{term}',d.pub,p.{field},p.part,
            'general_only',NULL,'historical_code_csmar_panda',concat_ws('|',p.editions,d.member,
             n.src_member||'@'||n.src_start::VARCHAR),p.received,NULL
            FROM same_issuer p JOIN dates d ON d.period=p.part AND d.pub=p.pub
              AND d.symbol=CASE WHEN p.pub<'{EFFECTIVE}'::DATE THEN '{OLD[:6]}' ELSE '{ALIAS[:6]}' END
            JOIN {alias} n ON n.Stkcd=d.symbol AND n.Accper::DATE=p.part AND n.{code}::DECIMAL(32,2)=p.{field}
            WHERE n.IfCorrect='0' AND nullif(n.DeclareDate,'') IS NULL
              AND NOT EXISTS(SELECT 1 FROM events e WHERE e.Symbol=d.symbol AND e.stated_period=p.part
                AND (e.AccountingSubjectCode='{code}' OR e.AccountingSubjectCode IS NULL) AND (e.state_role='A' OR e.state_role IS NULL))
              AND EXISTS(SELECT 1 FROM alias_market WHERE decision='verified_direct_cap_alias')
              AND NOT EXISTS(SELECT 1 FROM ps o WHERE o.security_id=p.security_id AND o.part=p.part AND o.pub=p.pub
                  AND o.{field} IS DISTINCT FROM p.{field})""")
    c.execute("""INSERT INTO target SELECT f.sid,f.part,f.term,min(f.pub)::DATE,
        (SELECT max(hi) FROM q WHERE security_id='SZSE:300114') FROM candidates f
        WHERE f.route='historical_code_csmar_panda'
          AND NOT EXISTS(SELECT 1 FROM target t WHERE (t.sid,t.part,t.term)=(f.sid,f.part,f.term)) GROUP BY 1,2,3""")


def make_intervals(c):
    # A later carrier may explicitly restate a comparative number. It starts a new interval;
    # a conflicting number on the same publication day needs a separately resolved ordering.
    obs=','.join(f"('{term}',p.{field})" for term,field in FIELD.items())
    available={row[0] for row in c.execute('SHOW TABLES').fetchall()}
    if 'financial_revenue_pairs' in available:
        from .ml_complete_financial_revenue import repeat_revenue_boundaries
        repeat_revenue_boundaries(c)
    else:
        c.execute('CREATE OR REPLACE TEMP TABLE repeat_revenue_facts AS SELECT * FROM facts LIMIT 0')
    if 'alias_matching_observations' not in available:
        c.execute("""CREATE TEMP TABLE alias_matching_observations(sid VARCHAR,part DATE,term VARCHAR,pub DATE,
            amt DECIMAL(32,2),version_id VARCHAR)""")
    c.execute(f"""CREATE TEMP TABLE observations9 AS SELECT t.sid,t.part,t.term,p.pub,o.amt::DECIMAL(32,2) amt,
        CASE WHEN p.security_id='SZSE:300114' AND p.copies=2 AND EXISTS(SELECT 1 FROM same_issuer a
            WHERE (a.part,a.pub)=(p.part,p.pub)) THEN 1 WHEN p.security_id='SZSE:300114' AND p.copies=2 AND EXISTS(
            SELECT 1 FROM alias_matching_observations a WHERE (a.sid,a.part,a.term,a.pub,a.amt,a.version_id)=
            (t.sid,t.part,t.term,p.pub,o.amt::DECIMAL(32,2),p.version_id)) THEN 1 ELSE p.copies END copies,p.version_id,p.balance_check
        FROM target t JOIN ps p ON p.security_id=t.sid AND p.part=t.part
        CROSS JOIN LATERAL (VALUES {obs}) o(term,amt) WHERE o.term=t.term""")
    c.execute("""CREATE TEMP TABLE bounds AS
        SELECT t.sid,t.part,t.term,e.event_day::DATE pub FROM target t JOIN events e ON e.security_id=t.sid
        AND (e.stated_period=t.part OR e.stated_period IS NULL AND try_cast(e.CorrectionYear AS INT)=year(t.part))
        JOIN mapping9 m ON t.term=m.term AND (m.code=e.AccountingSubjectCode OR nullif(e.AccountingSubjectCode,'') IS NULL
          OR t.term='ordinary_book' AND e.ReportObject='1')
        UNION SELECT t.sid,t.part,t.term,n.pub FROM target t JOIN notices n ON n.Symbol=left(t.sid,6) AND n.yr=year(t.part)
        UNION SELECT t.sid,t.part,t.term,g.day::DATE FROM target t JOIN guards g ON g.security_id=t.sid
          AND g.report_period=year(t.part)::VARCHAR||'q'||quarter(t.part)::VARCHAR JOIN mapping9 m ON m.term=t.term
          AND m.field=g.field WHERE nullif(g.field_guard,'') IS NOT NULL
        UNION SELECT t.sid,t.part,t.term,j.disclosure_date::DATE FROM target t JOIN journal j ON j.security_id=t.sid
          AND j.report_period=year(t.part)::VARCHAR||'q'||quarter(t.part)::VARCHAR JOIN mapping9 m ON m.term=t.term AND m.field=j.field
        UNION SELECT t.sid,t.part,t.term,f.starts-1 FROM target t
            JOIN (SELECT * FROM facts EXCEPT SELECT * FROM repeat_revenue_facts) f
            ON (t.sid,t.part,t.term)=(f.security_id,f.part,f.term)""")
    for tab,terms in [('ins',('profit','parent_profit','revenue')),('bal',('assets','liabilities','parent_equity','ordinary_book')),('flows',('ocf',))]:
        c.execute(f"""INSERT INTO bounds SELECT t.sid,t.part,t.term,try_cast(trim(v) AS DATE)
            FROM target t JOIN {tab} a ON a.Stkcd=left(t.sid,6) AND a.Accper::DATE=t.part,
            unnest(string_split(a.DeclareDate,',')) d(v) WHERE t.term IN ({','.join(repr(x) for x in terms)})
              AND nullif(trim(v),'') IS NOT NULL""")
    if 'new_revisions' in {name for (name,) in c.sql('SHOW TABLES').fetchall()}:
        c.execute("""INSERT INTO bounds SELECT DISTINCT t.sid,t.part,t.term,n.pub FROM target t
            JOIN new_revisions n ON n.sid=t.sid AND n.part=t.part""")
    opening_comparisons(c)
    build_opening_policy(c)
    c.execute("""CREATE TEMP TABLE decisions AS SELECT p.*,CASE
        WHEN count(DISTINCT p.amt) OVER(PARTITION BY p.sid,p.part,p.term,p.pub,p.template)>1 THEN 'same_day_disagreement'
        WHEN NOT coalesce(k.observation_ok,false) AND EXISTS(SELECT 1 FROM observations9 o WHERE (o.sid,o.part,o.term)=(p.sid,p.part,p.term) AND
          (o.pub IS NULL OR o.pub=p.pub AND (o.copies<>1 OR (o.amt IS NOT NULL AND (o.amt<>p.amt OR o.balance_check<>'pass')))))
          THEN 'panda_version_conflict'
        WHEN EXISTS(SELECT 1 FROM bounds b WHERE (b.sid,b.part,b.term)=(p.sid,p.part,p.term) AND b.pub IS NULL)
          THEN 'undated_revision'
        WHEN NOT coalesce(k.guard_ok,false) AND EXISTS(SELECT 1 FROM guards g JOIN mapping9 m ON m.field=g.field WHERE m.term=p.term AND g.security_id=p.sid AND
          g.report_period=year(p.part)::VARCHAR||'q'||quarter(p.part)::VARCHAR AND g.day=p.pub AND nullif(g.field_guard,'') IS NOT NULL)
          THEN 'accounting_basis_guard'
        WHEN NOT starts_with(p.route,'printed_') AND EXISTS(SELECT 1 FROM notices n WHERE n.Symbol=left(p.sid,6) AND n.yr IN(year(p.part),year(p.carrier)) AND n.pub=p.pub)
          THEN 'same_day_correction_review'
        WHEN EXISTS(SELECT 1 FROM facts f WHERE (f.security_id,f.part,f.term)=(p.sid,p.part,p.term) AND f.starts=p.pub+1
          AND (f.route='same_day_amount_conflict' OR f.amount IS NOT NULL AND f.amount<>p.amt)) THEN 'existing_source_conflict'
        WHEN EXISTS(SELECT 1 FROM journal j JOIN mapping9 m ON m.field=j.field WHERE m.term=p.term AND j.security_id=p.sid AND
          j.report_period=year(p.part)::VARCHAR||'q'||quarter(p.part)::VARCHAR AND j.disclosure_date=p.pub
          AND (j.status<>'valid' OR j.value IS DISTINCT FROM p.amt)) THEN 'known_issuer_conflict'
        WHEN EXISTS(SELECT 1 FROM scope_events g WHERE g.security_id=p.sid AND g.pub<=p.pub
          AND (g.part=p.part OR g.review_period=p.carrier) AND (g.scope_change OR p.term='parent_profit'))
          THEN 'comparative_scope_change'
        ELSE 'accepted' END decision FROM candidates p LEFT JOIN opening_policy k
        USING(sid,part,term,pub,carrier,template,witness,amt,route)
        WHERE p.amt IS NOT NULL AND p.pub>=p.part
        AND p.carrier>=p.part AND p.pub>=p.carrier AND isfinite(p.amt)""")
    c.execute("""CREATE TEMP TABLE proofs AS SELECT sid,part,term,pub,amt,carrier,template,entity,route,witness,received,
        least(cutoff,(SELECT min(b.pub) FROM bounds b WHERE (b.sid,b.part,b.term)=(p.sid,p.part,p.term) AND b.pub>p.pub),
             (SELECT min(o.pub) FROM observations9 o WHERE (o.sid,o.part,o.term)=(p.sid,p.part,p.term)
              AND o.pub>p.pub AND (o.copies<>1 OR o.amt IS DISTINCT FROM p.amt OR o.balance_check<>'pass')),
             (SELECT min(d.pub) FROM decisions d WHERE (d.sid,d.part,d.term,d.template)=(p.sid,p.part,p.term,p.template)
              AND d.pub>p.pub),(SELECT min(n.pub) FROM notices n WHERE n.Symbol=left(p.sid,6) AND n.yr=year(p.carrier)
              AND n.pub>p.pub),
             (SELECT min(g.pub) FROM scope_events g WHERE g.security_id=p.sid AND g.pub>p.pub
              AND (g.part=p.part OR g.review_period=p.carrier) AND (g.scope_change OR p.term='parent_profit')),
             (SELECT min(g.pub) FROM new_revisions g WHERE g.sid=p.sid AND g.part=p.carrier AND g.pub>p.pub)) last_day
        FROM decisions p WHERE decision='accepted' AND (cutoff IS NULL OR cutoff>pub)
        QUALIFY row_number() OVER(PARTITION BY sid,part,term,template,pub ORDER BY (route LIKE '%print%') DESC,
          (route IN ('v8_interval','v7_interval')) ASC, route,witness)=1""")


def evidence(settings,pins,*,include_filings=False):
    r=PublicationReader(settings)
    deps=dict(plan=pins['plan'],market=pins['market'],v8=read(V8)['evidence'],implementation=sha256(Path(__file__)),
              v7=read(V7)['evidence'],history=read(V4)['history'],cap=read(CAP)['sources'],
              financial=r.json(read(V5)['evidence'])['dependencies']['financial'])
    if 'directory' in pins:deps['directory']=pins['directory']
    if include_filings:
        deps['filings']=pins['filings']
        deps['opening_roles']=sha256(Path(__file__).with_name('ml_complete_opening_roles.py'))
        deps['printed_issuer_identity']=sha256(Path(__file__).with_name('ml_complete_issuer_alias.py'))
        deps['financial_revenue']=sha256(Path(__file__).with_name('ml_complete_financial_revenue.py'))
        deps['ordinary_equity']=sha256(Path(__file__).with_name('ml_complete_equity_bridge.py'))
        deps['ownership_profits']=sha256(Path(__file__).with_name('ml_complete_profit_identity.py'))
        deps['issuer_period_originals']=sha256(Path(__file__).with_name('ml_complete_alias_originals.py'))
    root=settings.reports/NAME/'evidence'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config=CONNECT) as c:
            proposals(c,r,pins,printed=include_filings)
            if include_filings:
                src=r.json(pins['filings'])['outputs']
                bind_ref(c,r,'print9',src['cells'])
                c.execute("""INSERT INTO candidates SELECT DISTINCT p.sid,p.part,p.term,p.pub,p.amt,p.carrier,
                    p.template,p.entity,p.route,p.witness,p.received,NULL FROM print9 p
                    JOIN target t ON (p.sid,p.part,p.term)=(t.sid,t.part,t.term) WHERE p.pub<t.hi""")
                from .ml_complete_financial_revenue import register_financial_revenue
                from .ml_complete_equity_bridge import add_equity_bridges
                from .ml_complete_profit_identity import add_profit_identity_candidates
                from .ml_complete_alias_originals import add_reviewed_alias_originals
                register_financial_revenue(c,r,pins)
                add_equity_bridges(c,r,pins)
                catalog=r.json(r.json(read(V4)['history'])['dependencies']['catalog'])
                add_profit_identity_candidates(c,{d['id']:d for d in r.json(catalog['outputs']['fields'])})
                add_reviewed_alias_originals(c,r,pins)
            make_intervals(c)
            if include_filings:
                from .ml_complete_issuer_alias import add_printed_aliases
                if add_printed_aliases(c,r,pins):
                    for name in ('proofs','decisions','bounds','observations9'):
                        c.execute('DROP TABLE '+name)
                    make_intervals(c)
            paths={k:out/(k+'.parquet') for k in ('proofs','decisions','field_status','main_dates')}
            if include_filings:
                paths['alias_origin_candidates']=out/'alias_origin_candidates.parquet'
                save(c,'FROM alias_origin_candidates ORDER BY sid,part,term,pub,witness',paths['alias_origin_candidates'])
                paths['equity_bridge_audit']=out/'equity_bridge_audit.parquet'
                save(c,'FROM equity_bridge_audit ORDER BY sid,part,pub,document_id,witness',paths['equity_bridge_audit'])
                paths['profit_identity_checks']=out/'profit_identity_checks.parquet'
                save(c,'FROM profit_identity_checks ORDER BY sid,part,term,pub,witness',paths['profit_identity_checks'])
                paths['financial_revenue_pairs']=out/'financial_revenue_pairs.parquet'
                save(c,'FROM financial_revenue_pairs ORDER BY sid,part,pub',paths['financial_revenue_pairs'])
                paths['repeated_revenue_states']=out/'repeated_revenue_states.parquet'
                save(c,'FROM repeat_revenue_facts ORDER BY security_id,part,starts',paths['repeated_revenue_states'])
                paths['opening_reconciliations']=out/'opening_reconciliations.parquet'
                save(c,'FROM opening_comparisons ORDER BY sid,part,term,pub,witness',paths['opening_reconciliations'])
            save(c,'FROM main_dates ORDER BY symbol,period,pub',paths['main_dates'])
            save(c,'FROM proofs ORDER BY sid,part,term,template,pub',paths['proofs'])
            save(c,'FROM decisions ORDER BY sid,part,term,pub,route',paths['decisions'])
            save(c,"""SELECT t.*, (SELECT count(*) FROM candidates p WHERE (p.sid,p.part,p.term)=(t.sid,t.part,t.term)) observations,
                (SELECT count(*) FROM proofs p WHERE (p.sid,p.part,p.term)=(t.sid,t.part,t.term) AND p.pub<t.hi
                    AND (p.last_day IS NULL OR p.last_day>=t.lo)) accepted_intervals FROM target t ORDER BY 1,2,3""",paths['field_status'])
            stats=dict(intervals=c.sql('select count(*) from proofs').fetchall()[0][0])
            return paths,stats
    with exclusive_file_lock(settings.state/(NAME+'-evidence.lock')):
        checkpoint(settings,r,root,deps,produce)
    return file_reference(settings,root/'manifest.json')
