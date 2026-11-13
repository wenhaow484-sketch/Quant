"""把定向查到的金额变成带首披、终止日和原始定位的证据。消费端仍按财报口径验收。"""
from pathlib import Path

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_coverage_queue import NAME,V4,V5,V6,bind_ref
from .ml_finance_history import OBJECT,label_matches
from .replay_inputs import FrozenReader
from .style_cap_panel import PINS as CAP
from .style_coverage_sources import TERMS,bind
from .style_panel import save


def sources(c,r,pins):
    hist=r.json(read(V4)['history'])
    cat=r.json(hist['dependencies']['catalog'])
    wide=r.json(cat['dependencies']['wide'])
    definitions={x['id']:x for x in r.json(cat['outputs']['fields'])}
    for term,(field,table,code) in TERMS.items():
        item=definitions['csmar.'+table+'.'+code]
        if item['unit']!='元' or len(item['source_definitions'])!=1:
            raise ValueError('unverified currency or definition: '+term)
    for table in ('FS_Comins','FS_Combas','FS_Comscfi','FS_Comscfd','FN_FN046','FI_T1','AEC_FinResAnn'):
        parts=list(wide['parts'][table].values())
        if not parts or any(p['rejected'] for p in parts) or any(e['table']==table for e in wide['failed']):
            raise ValueError('incomplete native source: '+table)
        bind(c,table,[r.file(p['parquet']) for p in parts])
    prev=r.json(read(V5)['evidence'])['dependencies']
    core=r.json(prev['financial'])
    bind(c,'panda',[r.file(p['file']) for p in core['partitions']])
    versions=r.json(read(V6)['versions'])['outputs']
    for tbl,ref in [('queue',r.json(pins['plan'])['outputs']['queue']),('dates',hist['outputs']['dates']),
                    ('existing',hist['outputs']['facts']),('journal',hist['dependencies']['journal']),
                    ('guards',r.json(prev['repair'])['outputs']['field_events']),('events',cat['events']),
                    ('printed_old',core['independent_checks']),('reviewed',versions['assessment']),
                    ('comparisons',versions['comparison_guards']),('books',r.json(read(CAP)['sources'])['outputs']['statements'])]:
        bind_ref(c,r,tbl,ref)
    c.create_function('q7_subject',label_matches)
    c.execute("""CREATE TEMP TABLE requested AS SELECT security_id,part,term FROM queue WHERE security_id=stock_code
        UNION SELECT security_id,part,'parent_equity' FROM queue WHERE term='ordinary_book' AND security_id=stock_code""")
    c.execute("""CREATE TEMP TABLE regular AS SELECT DISTINCT Stkcd symbol,Accper::DATE period
        FROM FI_T1 WHERE Typrep='A' AND Source='0'""")
    arms=[]; frames=[]
    for term,(field,table,code) in TERMS.items():
        arms.append(f"""SELECT q.*,s.src_member member,s.src_start pos,d.pub,d.member date_member,s.IfCorrect flag,
            s.DeclareDate declared,'{code}' code,'{OBJECT[table]}' obj,'{field}' native,
            try_cast(s.{code} AS DECIMAL(30,2)) amt FROM requested q JOIN {table} s ON left(q.security_id,6)=s.Stkcd
            AND s.Accper::DATE=q.part AND s.Typrep='A' AND q.term='{term}'
            JOIN dates d ON d.symbol=s.Stkcd AND d.period=q.part JOIN regular z ON z.symbol=d.symbol AND z.period=d.period
            QUALIFY count(*) OVER(PARTITION BY q.security_id,q.part,q.term)=1""")
        frames.append(f"""SELECT q.*,p.announced_on::DATE pub,p.if_adjusted,p.version_id,p.retrieved_at,
            try_cast(p.{field} AS DECIMAL(30,2)) amt,p.stock_code=p.security_id AND p.balance_check='pass'
            AND p.current_assets IS NOT NULL AND p.current_liabilities IS NOT NULL
            AND p.reported_unit IN ('元','unspecified_by_supplier') AND p.reported_currency IN ('CNY','unspecified_by_supplier')
            AND p.accounting_standard IN ('PRC_CAS','unspecified_by_supplier') compatible
            FROM requested q JOIN panda p ON q.security_id=p.security_id AND q.part=p.report_end::DATE WHERE q.term='{term}'""")
    c.execute('CREATE TEMP TABLE fs AS '+' UNION ALL '.join(arms))
    c.execute('CREATE TEMP TABLE snapshots AS SELECT *,count(*) OVER(PARTITION BY security_id,part,term,pub) versions FROM ('+
              ' UNION ALL '.join(frames)+') x')
    c.execute("""CREATE TEMP TABLE first_pair AS SELECT f.*,p.version_id,p.retrieved_at FROM fs f JOIN snapshots p
        USING(security_id,part,term,pub) WHERE p.if_adjusted=0 AND p.versions=1 AND p.compatible AND p.amt=f.amt""")
    c.execute("""CREATE TEMP TABLE subjects AS SELECT f.security_id,f.part,f.term,e.event_day::DATE pub,
        e.AnnouncementID notice,e.after_yuan,e.before_yuan,e.adjustment_yuan,
        coalesce(e.state_role='A' AND e.ReportObject=f.obj AND e.AccountingSubjectCode=f.code
        AND q7_subject(f.term,e.AccountingSubject) AND e.link_status IN ('matched_id','matched_composite')
        AND e.amount_status IN ('exact','within_display_precision','adjustment_missing','before_missing')
        AND e.after_yuan=f.amt,false) matches_after FROM fs f JOIN events e ON e.security_id=f.security_id
        AND (e.stated_period::DATE=f.part OR (e.stated_period IS NULL AND try_cast(e.CorrectionYear AS INTEGER)=year(f.part)))
        WHERE (e.state_role='A' OR e.state_role IS NULL) AND (e.AccountingSubjectCode=f.code
        OR q7_subject(f.term,coalesce(e.AccountingSubject,'')) OR (nullif(e.AccountingSubjectCode,'') IS NULL
        AND (e.ReportObject=f.obj OR e.ReportObject IS NULL)))""")
    tags=','.join(f"('{t}','{field}')" for t,(field,_,_) in TERMS.items())
    c.execute(f'CREATE TEMP VIEW fields AS SELECT * FROM (VALUES {tags}) x(term,field)')
    c.execute("""CREATE TEMP TABLE proposals(security_id VARCHAR,part DATE,term VARCHAR,pub DATE,amt DECIMAL(30,2),
        route VARCHAR,member VARCHAR,locator VARCHAR,witness VARCHAR,received_at TIMESTAMPTZ)""")
    return definitions


def statement_proofs(c):
    # 同一合并科目的独立本期行可支持后来才更正过的主表；只开放到下一次信息变化。
    c.execute("""CREATE TEMP VIEW indirect AS SELECT Stkcd symbol,Accper::DATE period,D000101000::DECIMAL(30,2) amt,
        src_member||'@'||src_start::VARCHAR witness FROM FS_Comscfi WHERE Typrep='A' AND IfCorrect='0'
        AND nullif(DeclareDate,'') IS NULL QUALIFY count(*) OVER(PARTITION BY Stkcd,Accper)=1""")
    c.execute("""CREATE TEMP VIEW movements AS SELECT Stkcd symbol,Accper::DATE period,Typrep,SubjectCode,
        Fn04607::DECIMAL(30,2) profit,Fn04643::DECIMAL(30,2) equity,src_member||'@'||src_start::VARCHAR witness
        FROM FN_FN046 WHERE DataSources='0' AND Typrep IN ('A','C') AND month(Accper::DATE)=12
        QUALIFY count(*) OVER(PARTITION BY Stkcd,Accper,Typrep,SubjectCode)=1""")
    c.execute("""CREATE TEMP TABLE notice_days AS SELECT DISTINCT a.Symbol symbol,try_cast(trim(y) AS INTEGER) yr,
        try_cast(a.DeclareDate AS DATE) pub,a.AnnouncementID notice FROM AEC_FinResAnn a,
        unnest(string_split(a.Accper,',')) ys(y)""")
    c.execute("""CREATE TEMP TABLE declared AS SELECT DISTINCT f.security_id,f.part,f.term,try_cast(trim(d) AS DATE) pub
        FROM fs f,unnest(string_split(f.declared,',')) days(d) WHERE nullif(trim(d),'') IS NOT NULL""")
    # 有后续更正时，首披的供应商快照须与主表相符，而且每个更正日均有具名、已链接的其他科目明细。
    # 这里核准首披金额，到下一次公告即截止。仅有一张表的标记或空明细均不能触发这条路径。
    c.execute("""CREATE TEMP TABLE other_notices AS SELECT f.security_id,f.part,f.term,d.pub,n.notice,
        count(e.src_member)>0 AND bool_and(coalesce(e.security_id=f.security_id AND e.event_day::DATE=d.pub
        AND e.stated_period IS NOT NULL AND e.ReportObject IN ('1','2','3','4') AND e.state_role IN ('A','B','C','D')
        AND e.link_status IN ('matched_id','matched_composite') AND nullif(e.AccountingSubjectCode,'') IS NOT NULL
        AND nullif(e.AccountingSubject,'') IS NOT NULL AND e.AccountingSubjectCode<>f.code
        AND NOT q7_subject(f.term,e.AccountingSubject),false)) specified_other
        FROM first_pair f JOIN declared d USING(security_id,part,term) LEFT JOIN notice_days n
        ON n.symbol=left(f.security_id,6) AND n.yr=year(f.part) AND n.pub=d.pub
        LEFT JOIN events e ON e.AnnouncementID=n.notice WHERE f.flag='1' GROUP BY ALL""")
    c.execute("""INSERT INTO proposals WITH confirmed AS (SELECT security_id,part,term,min(pub) earliest,
        string_agg(DISTINCT notice,'|' ORDER BY notice) notices FROM other_notices GROUP BY ALL
        HAVING bool_and(specified_other) AND count_if(pub IS NULL)=0)
        SELECT f.security_id,f.part,f.term,f.pub,f.amt,'original_with_itemized_other_corrections',f.member,f.pos::VARCHAR,
        f.date_member||'|'||f.version_id||'|'||n.notices,f.retrieved_at FROM first_pair f JOIN confirmed n USING(security_id,part,term)
        WHERE n.earliest>f.pub AND NOT EXISTS(SELECT 1 FROM subjects e WHERE
        (e.security_id,e.part,e.term)=(f.security_id,f.part,f.term)) AND NOT EXISTS(SELECT 1 FROM notice_days a
        WHERE a.symbol=left(f.security_id,6) AND a.yr=year(f.part) AND a.pub=f.pub)""")
    c.execute("""INSERT INTO proposals SELECT f.security_id,f.part,f.term,f.pub,f.amt,
        CASE WHEN f.flag='0' THEN 'dated_clean_statement' WHEN f.declared=f.pub::VARCHAR THEN 'dated_statement_at_first_disclosure'
             WHEN i.witness IS NOT NULL THEN 'original_indirect_net_profit' ELSE 'original_equity_movement' END,
        f.member,f.pos::VARCHAR,concat_ws('|',f.date_member,f.version_id,i.witness,m.witness),f.retrieved_at
        FROM first_pair f LEFT JOIN indirect i ON f.term='profit' AND i.symbol=left(f.security_id,6) AND i.period=f.part
        AND i.amt=f.amt AND NOT EXISTS (SELECT 1 FROM events e WHERE e.security_id=f.security_id AND e.stated_period=f.part
        AND (e.ReportObject='3' OR e.ReportObject IS NULL) AND (e.state_role='A' OR e.state_role IS NULL)
        AND (e.event_day IS NULL OR e.event_day::DATE<=f.pub))
        LEFT JOIN movements m ON m.symbol=left(f.security_id,6) AND m.period=f.part AND m.Typrep='A'
        AND ((f.term='parent_profit' AND m.SubjectCode='11' AND m.profit=f.amt)
         OR (f.term='profit' AND m.SubjectCode='15' AND m.profit=f.amt)
         OR (f.term='parent_equity' AND m.SubjectCode='11' AND m.equity=f.amt))
        AND NOT EXISTS (SELECT 1 FROM events e WHERE e.security_id=f.security_id AND e.stated_period=f.part
            AND (e.ReportObject='4' OR e.ReportObject IS NULL) AND (e.state_role='A' OR e.state_role IS NULL)
            AND (e.event_day IS NULL OR e.event_day::DATE<=f.pub))
        WHERE ((f.flag='0' AND nullif(f.declared,'') IS NULL) OR (f.flag='1' AND (f.declared=f.pub::VARCHAR
            OR ((i.witness IS NOT NULL OR m.witness IS NOT NULL) AND f.declared>f.pub::VARCHAR))))
        AND NOT EXISTS (SELECT 1 FROM declared d WHERE (d.security_id,d.part,d.term)=(f.security_id,f.part,f.term)
                         AND (d.pub IS NULL OR d.pub<f.pub))
        AND NOT EXISTS (SELECT 1 FROM subjects e WHERE (e.security_id,e.part,e.term)=(f.security_id,f.part,f.term)
            AND (e.pub IS NULL OR e.pub<=f.pub AND NOT e.matches_after))
        AND NOT EXISTS (SELECT 1 FROM notice_days a WHERE a.symbol=left(f.security_id,6) AND a.yr=year(f.part)
            AND a.pub=f.pub AND NOT EXISTS (SELECT 1 FROM events e WHERE e.AnnouncementID=a.notice
            AND e.security_id=f.security_id AND e.event_day::DATE=a.pub AND e.stated_period IS NOT NULL))
        AND NOT EXISTS (SELECT 1 FROM reviewed v WHERE v.security_id=f.security_id AND v.part=f.part AND f.term='parent_profit')""")
    # 上年全年比较列由本年年报承载。原期可缺独立首披，只能从载体年报实际公布后采用。
    c.execute("""INSERT INTO proposals SELECT q.security_id,q.part,q.term,d.pub,
        CASE WHEN q.term='parent_equity' THEN m.equity ELSE m.profit END,'annual_comparative_movement',
        m.witness,NULL,d.member||'|'||p.version_id,p.retrieved_at FROM requested q JOIN movements m
        ON m.symbol=left(q.security_id,6) AND m.Typrep='C' AND m.period=last_day(q.part+INTERVAL '1 year')::DATE
        AND ((q.term IN ('parent_equity','parent_profit') AND m.SubjectCode='11') OR (q.term='profit' AND m.SubjectCode='15'))
        JOIN dates d ON d.symbol=m.symbol AND d.period=m.period JOIN regular z ON z.symbol=d.symbol AND z.period=d.period
        JOIN snapshots p ON (p.security_id,p.part,p.term,p.pub)=(q.security_id,q.part,q.term,d.pub)
        AND p.if_adjusted=1 AND p.versions=1 AND p.compatible
        AND p.amt=CASE WHEN q.term='parent_equity' THEN m.equity ELSE m.profit END
        WHERE NOT EXISTS (SELECT 1 FROM events e WHERE e.security_id=q.security_id AND e.stated_period IN (q.part,m.period)
            AND (e.state_role IN ('A','C') OR e.state_role IS NULL) AND (e.event_day IS NULL OR e.event_day::DATE=d.pub))
        AND EXISTS (SELECT 1 FROM FS_Combas b WHERE b.Stkcd=m.symbol AND b.Accper::DATE=m.period AND b.Typrep='A'
            GROUP BY b.Stkcd,b.Accper HAVING count(*)=1 AND bool_and(b.IfCorrect='0' AND nullif(b.DeclareDate,'') IS NULL))""")


def book_proofs(c):
    # 以本期合并权益项目逐项加减作主证，首披的独立归母权益和资产负债表作对照。
    # 未列示工具余额只有在普通项目加总至分闭合、无相反项目、且四个金额均独立对上时才通过。
    c.execute("""CREATE TEMP TABLE book_checks AS SELECT b.*,p.total_equity,p.retrieved_at,p.version_id,
        p.versions=1 AND p.if_adjusted=0 AND p.balance_check='pass' AND p.current_assets IS NOT NULL
        AND p.current_liabilities IS NOT NULL AND p.reported_unit IN ('元','unspecified_by_supplier')
        AND p.reported_currency IN ('CNY','unspecified_by_supplier') AND p.accounting_standard IN ('PRC_CAS','unspecified_by_supplier')
        AND abs(p.parent_equity-b.parent)<0.005 AND abs(p.total_assets-b.assets)<0.005
        AND abs(p.total_liabilities-b.liabilities)<0.005 AND abs(p.total_equity-(b.assets-b.liabilities))<=0.01 AS paired,
        abs(b.parent-coalesce(b.instruments,0)-b.displayed_ordinary)<0.005 AS bridge
        FROM books b JOIN (SELECT *,count(*) OVER(PARTITION BY security_id,report_end,announced_on) versions FROM panda) p
        ON p.security_id=p.stock_code AND b.symbol=left(p.stock_code,6) AND p.report_end::DATE=b.period AND p.announced_on::DATE=b.disclosed
        WHERE b.a_clean AND NOT b.conflicting_parent_row AND b.parent IS NOT NULL AND b.capital IS NOT NULL""")
    checks=c.sql("""SELECT count_if(instruments<>0 AND paired AND bridge),
        count_if(instruments<>0 AND paired AND bridge AND abs(parent-displayed_ordinary)<0.005)
        FROM book_checks""").fetchall()[0]
    if not checks[0] or checks[1]:
        raise ValueError('ordinary-equity negative control failed')
    c.execute("""INSERT INTO proposals SELECT q.security_id,q.part,'ordinary_book',b.disclosed,b.displayed_ordinary,
        CASE WHEN instruments IS NULL THEN 'ordinary_components_at_disclosure' ELSE 'itemized_nonordinary_tools' END,
        b.a_member,b.a_offset::VARCHAR,b.version_id,b.retrieved_at FROM requested q JOIN book_checks b
        ON b.symbol=left(q.security_id,6) AND q.part=b.period JOIN regular rg ON rg.symbol=b.symbol AND rg.period=b.period
        WHERE q.term='ordinary_book' AND b.paired AND b.bridge AND
        ((b.a_reconciled AND b.children_blank_or_zero AND b.instruments IS NULL AND NOT b.stated_preferred
          AND (b.b_member IS NULL OR (b.b_clean AND b.b_reconciled)))
         OR (b.instruments IS NOT NULL AND b.instruments>=0 AND
            coalesce(b.preferred,0)+coalesce(b.perpetual,0)+coalesce(b.other_child,0)<=b.instruments))""")
    return dict(nonzero_instrument_controls=checks[0],false_zero=checks[1])


def republished_flows(c):
    """同季度累计比较列。只从实际载体公布次日起用，不用余额比较列推断上年同期末。"""
    carriers=[]
    for term in ('parent_profit','profit','revenue','ocf'):
        field,table,code=TERMS[term]
        carriers.append(f"""SELECT s.Stkcd symbol,s.Accper::DATE period,'{term}' term,s.{code}::DECIMAL(30,2) amt,
            s.src_member||'@'||s.src_start::VARCHAR witness FROM {table} s WHERE s.Typrep='A'
            QUALIFY count(*) OVER(PARTITION BY s.Stkcd,s.Accper)=1 AND s.IfCorrect='0' AND nullif(s.DeclareDate,'') IS NULL""")
    c.execute('CREATE TEMP VIEW carrier_native AS '+' UNION ALL '.join(carriers))
    current_value='CASE f.term '+ ' '.join("WHEN '"+term+"' THEN cur."+TERMS[term][0] for term in ('parent_profit','profit','revenue','ocf'))+' END'
    c.execute(f"""INSERT INTO proposals WITH terminal AS (SELECT security_id,part,term,max(pub) pub FROM declared
        GROUP BY ALL HAVING count_if(pub IS NULL)=0),observed AS (
        SELECT *,count(*) OVER(PARTITION BY security_id,report_end,announced_on) copies FROM panda)
        SELECT f.security_id,f.part,f.term,p.pub,p.amt,'dated_comparative_republication',f.member,f.pos::VARCHAR,
        concat_ws('|',p.version_id,cur.version_id,v.witness,dt.member,t.pub::VARCHAR),p.retrieved_at
        FROM fs f JOIN terminal t USING(security_id,part,term) JOIN snapshots p ON
        (p.security_id,p.part,p.term)=(f.security_id,f.part,f.term) AND p.if_adjusted=1 AND p.compatible
        AND p.versions=1 AND p.amt=f.amt AND p.pub>=t.pub AND p.pub>f.pub
        JOIN dates dt ON dt.symbol=left(f.security_id,6) AND dt.period=last_day(f.part+INTERVAL '1 year')::DATE AND dt.pub=p.pub
        JOIN regular z ON z.symbol=dt.symbol AND z.period=dt.period JOIN carrier_native v ON
        (v.symbol,v.period,v.term)=(dt.symbol,dt.period,f.term)
        JOIN observed cur ON cur.security_id=cur.stock_code AND cur.security_id=f.security_id AND cur.report_end::DATE=dt.period
        AND cur.announced_on::DATE=p.pub AND cur.if_adjusted=0 AND cur.copies=1 AND cur.balance_check='pass'
        AND cur.current_assets IS NOT NULL AND cur.current_liabilities IS NOT NULL AND abs(({current_value})-v.amt)<0.005
        AND cur.reported_currency IN ('CNY','unspecified_by_supplier') AND cur.reported_unit IN ('元','unspecified_by_supplier')
        AND cur.accounting_standard IN ('PRC_CAS','unspecified_by_supplier') WHERE f.flag='1' AND t.pub>=f.pub
        AND (t.pub=f.pub OR EXISTS(SELECT 1 FROM notice_days n WHERE n.symbol=dt.symbol AND n.yr=year(f.part) AND n.pub=t.pub))
        AND NOT EXISTS (SELECT 1 FROM subjects e WHERE (e.security_id,e.part,e.term)=(f.security_id,f.part,f.term)
          AND (e.pub IS NULL OR e.pub<=p.pub AND NOT e.matches_after))
        AND NOT EXISTS (SELECT 1 FROM snapshots s WHERE (s.security_id,s.part,s.term)=(f.security_id,f.part,f.term)
          AND s.pub BETWEEN t.pub AND p.pub AND (s.versions<>1 OR s.amt IS DISTINCT FROM f.amt OR NOT s.compatible))
        AND NOT EXISTS (SELECT 1 FROM existing e WHERE (e.security_id,e.part,e.term)=(f.security_id,f.part,f.term)
          AND e.starts<=p.pub+1 AND e.route='same_day_amount_conflict')""")


def issuer_proofs(c,r,cells):
    rows=r.json(cells)['rows']
    columns=['symbol','part','field','pub','amt','doc','page','basis','received','carrier','side']
    def quarter_end(q):
        from calendar import monthrange
        from datetime import date
        y,m=int(q[:4]),3*int(q[-1])
        return date(y,m,monthrange(y,m)[1])
    records=[(x['stock_code'],quarter_end(x['report_period']),x['field'],x['disclosure_date'],x['amount_cny'],
              x['document_sha256'],x['pdf_page'],(x.get('prior_basis') or [None,'explicit'])[1],
              x['received_at'],quarter_end(x['carrier']),x['column']) for x in rows]
    if records:
        c.register('printed_new',pd.DataFrame(records,columns=columns))
        c.execute("""INSERT INTO proposals SELECT q.security_id,q.part,q.term,d.pub,z.amt,'targeted_filing_'||z.side,
            z.doc,z.page::VARCHAR,z.basis,z.received::TIMESTAMPTZ FROM printed_new z JOIN fields k USING(field)
            JOIN requested q ON (q.security_id,q.part,q.term)=(z.symbol,z.part,k.term) JOIN dates d ON d.symbol=left(z.symbol,6)
            AND d.period=z.carrier AND d.pub=z.pub::DATE""")
    c.execute("""INSERT INTO proposals SELECT q.security_id,q.part,q.term,z.disclosure_date::DATE,
        z.amount_cny::DECIMAL(30,2),'archived_filing_'||z."column",z.document_sha256,z.pdf_page::VARCHAR,
        coalesce(z.prior_basis_document,z.source_url),z.pdf_received_at::TIMESTAMPTZ FROM printed_old z JOIN fields k USING(field)
        JOIN requested q ON q.security_id=z.stock_code AND q.term=k.term AND z.report_period=year(q.part)::VARCHAR||'q'||quarter(q.part)::VARCHAR
        WHERE z.reason IN ('matched','official_filing_without_supplier_row') AND z.issuer_check IN ('labelled_stock_code','prior_confirmed_cover_name')
        AND z.currency='CNY' AND z.accounting_standard='PRC_CAS' AND z.scope='consolidated' AND z.original_unit='元'
        AND z.document_kind IN ('report','corrected_report') AND z.pdf_page>0 AND length(z.document_sha256)=64
        AND NOT coalesce(z.independent_conflict,false) AND nullif(z.evidence_issue,'') IS NULL
        AND ((z."column"='current' AND z.period_basis IN ('instant','ytd')) OR (z."column"='comparative' AND z.period_basis='ytd'))""")


def intervals(c):
    # 日期只到日时，当天仍用上一版；新的观察及失效均从次日生效。留住无终值的冲突。
    c.execute("""CREATE TEMP TABLE fences AS SELECT security_id,part,term,pub FROM declared
        UNION SELECT security_id,part,term,pub FROM subjects
        UNION SELECT q.security_id,q.part,q.term,e.event_day::DATE FROM requested q JOIN events e
            ON e.security_id=q.security_id AND (e.stated_period=q.part OR (e.stated_period IS NULL
            AND try_cast(e.CorrectionYear AS INTEGER)=year(q.part)))
        UNION SELECT p.security_id,p.part,p.term,e.event_day::DATE FROM proposals p JOIN events e
            ON (p.route LIKE '%comparative%' OR p.route='dated_comparative_republication') AND e.security_id=p.security_id
            AND e.stated_period=last_day(p.part+INTERVAL '1 year')::DATE
        UNION SELECT p.security_id,p.part,p.term,n.pub FROM proposals p JOIN notice_days n
            ON p.route LIKE '%comparative%' AND n.symbol=left(p.security_id,6) AND n.yr=year(p.part)+1
        UNION SELECT q.security_id,q.part,q.term,n.pub FROM requested q JOIN notice_days n
        ON n.symbol=left(q.security_id,6) AND n.yr=year(q.part)
        UNION SELECT q.security_id,q.part,q.term,g.day::DATE FROM requested q JOIN fields f USING(term) JOIN guards g
        ON g.security_id=q.security_id AND g.report_period=year(q.part)::VARCHAR||'q'||quarter(q.part)::VARCHAR
        AND g.field=f.field WHERE nullif(g.field_guard,'') IS NOT NULL
        UNION SELECT q.security_id,q.part,q.term,j.disclosure_date::DATE FROM requested q JOIN fields f USING(term) JOIN journal j
        ON j.security_id=q.security_id AND j.report_period=year(q.part)::VARCHAR||'q'||quarter(q.part)::VARCHAR AND j.field=f.field
        UNION SELECT e.security_id,e.part,e.term,e.starts-1 FROM existing e JOIN requested USING(security_id,part,term)
        UNION SELECT q.security_id,q.part,'ordinary_book',p.announced_on::DATE FROM requested q JOIN panda p
        ON p.security_id=q.security_id AND p.report_end::DATE=q.part WHERE q.term='ordinary_book'
        UNION SELECT q.security_id,q.part,'ordinary_book',g.day::DATE FROM requested q JOIN guards g
        ON g.security_id=q.security_id AND g.report_period=year(q.part)::VARCHAR||'q'||quarter(q.part)::VARCHAR
        AND g.field='parent_equity' WHERE q.term='ordinary_book' AND nullif(g.field_guard,'') IS NOT NULL""")
    c.execute("""CREATE TEMP TABLE verdict AS WITH proposed AS (SELECT *,min(amt) OVER w lo,max(amt) OVER w hi FROM proposals
        WHERE amt IS NOT NULL AND pub>=part WINDOW w AS (PARTITION BY security_id,part,term,pub))
        SELECT p.*,CASE WHEN lo<>hi THEN 'sources_disagree'
        WHEN EXISTS (SELECT 1 FROM snapshots s WHERE (s.security_id,s.part,s.term)=(p.security_id,p.part,p.term)
            AND (s.pub=p.pub OR s.pub IS NULL) AND (s.versions<>1 OR s.amt IS NOT NULL AND (NOT s.compatible OR s.amt<>p.amt)))
          THEN 'supplier_version_conflict'
        WHEN EXISTS (SELECT 1 FROM subjects e WHERE (e.security_id,e.part,e.term)=(p.security_id,p.part,p.term)
            AND (e.pub IS NULL OR e.pub=p.pub AND NOT e.matches_after)) THEN 'unresolved_subject'
        WHEN p.route LIKE '%comparative%' AND EXISTS (SELECT 1 FROM notice_days n WHERE
            n.symbol=left(p.security_id,6) AND n.yr=year(p.part)+1 AND (n.pub IS NULL OR n.pub=p.pub))
            THEN 'carrier_revision_on_public_day'
        WHEN EXISTS (SELECT 1 FROM guards g JOIN fields k USING(field) WHERE g.security_id=p.security_id
            AND (k.term=p.term OR (k.term='parent_equity' AND p.term='ordinary_book'))
            AND g.report_period=year(p.part)::VARCHAR||'q'||quarter(p.part)::VARCHAR AND g.day::DATE=p.pub
            AND nullif(g.field_guard,'') IS NOT NULL) THEN 'field_guard'
        WHEN EXISTS (SELECT 1 FROM existing o WHERE (o.security_id,o.part,o.term)=(p.security_id,p.part,p.term)
            AND o.starts=p.pub+1 AND (o.route='same_day_amount_conflict' OR abs(o.amount-p.amt)>=0.005)) THEN 'frozen_conflict'
        WHEN EXISTS (SELECT 1 FROM reviewed v WHERE v.security_id=p.security_id AND v.part=p.part AND p.term='parent_profit')
          THEN 'use_frozen_v6_review'
        WHEN EXISTS (SELECT 1 FROM fences b WHERE (b.security_id,b.part,b.term)=(p.security_id,p.part,p.term) AND b.pub IS NULL)
          THEN 'undated_event' ELSE 'admitted' END decision FROM proposed p""")
    c.execute("""CREATE TEMP TABLE proofs AS WITH dated AS (SELECT p.*,
        least((SELECT min(b.pub) FROM fences b WHERE (b.security_id,b.part,b.term)=(p.security_id,p.part,p.term) AND b.pub>p.pub),
          (SELECT min(s.pub) FROM snapshots s WHERE (s.security_id,s.part,s.term)=(p.security_id,p.part,p.term)
           AND s.pub>p.pub AND (s.versions<>1 OR NOT s.compatible OR s.amt IS DISTINCT FROM p.amt)),
          (SELECT min(v.pub) FROM verdict v WHERE (v.security_id,v.part,v.term)=(p.security_id,p.part,p.term) AND v.pub>p.pub))
          last_signal_day FROM verdict p WHERE p.decision='admitted')
        SELECT security_id,part,term,pub,amt,route,member,locator,witness,received_at,last_signal_day FROM dated
        QUALIFY row_number() OVER(PARTITION BY security_id,part,term,pub ORDER BY
          (route LIKE '%filing%') DESC,route,member,locator,witness)=1""")


def source_audits(c,r,pins):
    from .style_cap_panel import read_direct
    collection=r.json(pins['collection'])
    market=r.json(collection['market']) if collection['market'] else {'results':[],'network_transfers':[]}
    accepted=[x for x in market['results'] if x['status'] in ('OK','EMPTY')]
    read_direct(c,r,accepted)
    c.execute("""CREATE TEMP TABLE market_audit AS SELECT q.security_id,q.stock_code,q.part signal_day,
        d.direct_cap,d.batch_id,d.retrieved_at,CASE WHEN d.batch_id IS NULL THEN 'same_code_return_missing'
        WHEN d.direct_cap=0 THEN 'supplier_reconfirmed_zero' WHEN d.direct_cap>0 AND isfinite(d.direct_cap)
        THEN 'same_code_positive_revision' ELSE 'invalid_market_value' END decision
        FROM queue q LEFT JOIN direct d ON d.stock_code=q.stock_code AND d.trade_date=q.part WHERE q.term='market_cap'""")
    c.execute("""CREATE TEMP TABLE clock_audit AS SELECT q.security_id,q.stock_code,q.part signal_day,
        max(d.period) FILTER(WHERE d.pub<q.part AND q.part-d.period BETWEEN 0 AND 250) eligible_period,
        max(d.period) FILTER(WHERE d.pub<q.part) last_public_period,
        min(d.pub) FILTER(WHERE d.pub>=q.part AND q.part-d.period BETWEEN 0 AND 250) next_public,
        CASE WHEN eligible_period IS NOT NULL THEN 'identity_or_main_report_link_unresolved'
             WHEN last_public_period IS NOT NULL THEN 'no_public_report_inside_250_in_csmar'
             WHEN next_public IS NOT NULL THEN 'report_not_yet_public_in_csmar'
             ELSE 'no_matching_publication_in_csmar' END decision
        FROM queue q LEFT JOIN dates d ON d.symbol=left(q.stock_code,6) WHERE q.term='main_disclosure' GROUP BY ALL""")
    return dict(market_business=len(market['attempts']) if 'attempts' in market else 0,market_transfers=len(market['network_transfers']),
                filing_requests=collection['requests'].get('requests',0)+r.json(pins['basis'])['requests'].get('requests',0))


def build_evidence(settings,pins):
    r=FrozenReader(settings)
    deps={k:pins[k] for k in ('plan','cells','collection','basis')}
    deps.update(history=read(V4)['history'],v5=read(V5)['evidence'],v6=read(V6)['versions'],
                books=read(CAP)['sources'],engine=sha256(Path(__file__)),
                rules={name:sha256(Path(__file__).with_name(name+'.py')) for name in
                       ('ml_finance_history','ml_coverage_queue','style_cap_panel','style_coverage_sources')})
    folder=settings.reports/NAME/'evidence'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':3,'memory_limit':'2200MB'}) as c:
            sources(c,r,pins)
            statement_proofs(c)
            republished_flows(c)
            controls=book_proofs(c)
            issuer_proofs(c,r,pins['cells'])
            intervals(c)
            controls.update(source_audits(c,r,pins))
            paths={k:out/(k+'.parquet') for k in ('proofs','verdict','clock_audit','market_audit','review')}
            for k in ('proofs','verdict','clock_audit','market_audit'):
                save(c,'FROM '+k+' ORDER BY ALL',paths[k])
            save(c,"""WITH measured AS (SELECT q.security_id,q.part,q.term,f.pub csmar_pub,f.amt csmar_amount,f.flag,f.declared,
                EXISTS(SELECT 1 FROM first_pair a WHERE (a.security_id,a.part,a.term)=(q.security_id,q.part,q.term)) initial_agreement,
                (SELECT count(*) FROM proofs a WHERE (a.security_id,a.part,a.term)=(q.security_id,q.part,q.term)) intervals
                FROM requested q LEFT JOIN fs f USING(security_id,part,term)
                WHERE q.term IN (SELECT term FROM fields) OR q.term='ordinary_book')
                SELECT *, CASE WHEN intervals>0 THEN 'dated_proof' WHEN term='ordinary_book' THEN 'unresolved_common_equity_bridge'
                    WHEN csmar_amount IS NULL THEN 'no_unique_dated_csmar_amount' WHEN NOT initial_agreement THEN 'missing_or_conflicting_first_snapshot'
                    ELSE 'revision_or_scope_not_closed' END decision FROM measured ORDER BY ALL""",paths['review'])
            controls['intervals']=c.sql('SELECT count(*) FROM proofs').fetchall()[0][0]
            return paths,controls
    with exclusive_file_lock(settings.state/'ml-coverage-v7-evidence.lock'):
        checkpoint(settings,r,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')
