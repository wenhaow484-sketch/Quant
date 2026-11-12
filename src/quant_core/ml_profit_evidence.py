"""V5：为有报表级更正标记的金额建立可追到报表科目及公开日期的证据区间。"""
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
from .ml_finance_history import label_matches
from .ml_finance_plan import PINS as V4
from .replay_inputs import FrozenReader
from .style_coverage_sources import TERMS, bind
from .style_panel import save

NAME = 'ml_profit_v5'
RELEASE = PROJECT_ROOT/'config/ml_profit_release_v5.json'
TARGETS = ('parent_profit','profit','parent_equity','assets')


def checked_fields(fields):
    by_id = {x['id']:x for x in fields}
    required = {'csmar.FS_Comscfi.D000101000':'净利润','csmar.FS_Comins.B002000000':'净利润',
                'csmar.FS_Comins.B002000101':'归属于母公司所有者的净利润','csmar.FS_Combas.A001000000':'资产总计',
                'csmar.FS_Combas.A003100000':'归属于母公司所有者权益合计'}
    for key,name in required.items():
        info = by_id[key]
        if info['unit']!='元' or info['name']!=name or len(info['source_definitions'])!=1:
            raise ValueError('unexpected native CNY cell '+key)
    scope = by_id['csmar.FS_Comscfi.Typrep']['source_definitions']
    if not any('合并' in x['definition'] for x in scope.values()):
        raise ValueError('indirect statement scope is not documented')


def bind_inputs(con,r,deps):
    h = r.json(deps['history'])
    cat = r.json(h['dependencies']['catalog'])
    checked_fields(r.json(cat['outputs']['fields']))
    wide = r.json(cat['dependencies']['wide'])
    tables = ('FS_Comins','FS_Combas','FS_Comscfi','AEC_FinResAnn')
    for table in tables:
        parts = list(wide['parts'][table].values())
        if not parts or any(p['rejected'] for p in parts) or any(e['table']==table for e in wide['failed']):
            raise ValueError('incomplete frozen source '+table)
        bind(con,table,[r.file(p['parquet']) for p in parts])
    core = r.json(deps['financial'])
    for name,ref in [('lookup',h['outputs']['lookup_audit']),('old_facts',h['outputs']['facts']),
                     ('events',cat['events']),('prior_cells',core['independent_checks']),('journal',h['dependencies']['journal']),
                     ('guards',r.json(deps['repair'])['outputs']['field_events'])]:
        bind(con,name,[r.file(ref)])
    bind(con,'panda',[r.file(part['file']) for part in core['partitions']])
    con.create_function('matches_subject',label_matches)
    columns = ['symbol','part','term','day','value','page','column','document','url','received_at','basis']
    new = r.json(deps['filings'])
    con.register('issuer_cells',pd.DataFrame(new['rows'],columns=columns))


def candidates(con):
    pieces = []
    for term in TARGETS:
        panda,table,field = TERMS[term]
        obj = '2' if table=='FS_Comins' else '1'
        pieces.append(f"""SELECT l.security_id,l.part,l.term,'{field}' code,'{panda}' panda_field,'{obj}' obj,
            l.first_disclosure AS first_day,l.member,l.pos,cast(f.{field} AS DECIMAL(30,2)) amt
            FROM lookup l JOIN {table} f ON l.member=f.src_member AND l.pos=f.src_start
            AND f.Stkcd=left(l.security_id,6) AND f.Accper::DATE=l.part AND f.Typrep='A'
            WHERE l.term='{term}' AND l.flag='1' AND l.raw_present AND l.periodic
            AND l.declared=l.first_disclosure::VARCHAR AND f.IfCorrect='1' AND f.DeclareDate=l.declared""")
    con.execute('CREATE TEMP TABLE wanted AS '+' UNION ALL '.join(pieces))
    if con.sql('SELECT count(*)-count(DISTINCT(security_id,part,term)) FROM wanted').fetchall()[0][0]:
        raise ValueError('source locator is not unique')
    con.execute("""CREATE TEMP TABLE snapshots AS SELECT p.*,count(*) OVER
        (PARTITION BY p.security_id,p.report_end,p.announced_on) AS same_day_rows
        FROM panda p SEMI JOIN wanted w ON p.security_id=w.security_id AND p.report_end::DATE=w.part""")
    con.execute("""CREATE TEMP TABLE panda_match AS SELECT w.security_id,w.part,w.term,p.version_id,p.retrieved_at
        FROM wanted w JOIN snapshots p ON p.security_id=w.security_id AND p.stock_code=w.security_id
        AND p.report_end::DATE=w.part AND p.announced_on::DATE=w.first_day
        WHERE p.if_adjusted=0 AND p.same_day_rows=1 AND p.balance_check='pass'
        AND p.current_assets IS NOT NULL AND p.current_liabilities IS NOT NULL
        AND p.reported_currency IN ('unspecified_by_supplier','CNY') AND p.reported_unit IN ('unspecified_by_supplier','元')
        AND p.accounting_standard IN ('unspecified_by_supplier','PRC_CAS')
        AND abs((CASE w.term WHEN 'profit' THEN p.net_profit WHEN 'parent_profit' THEN p.parent_profit
                     WHEN 'assets' THEN p.total_assets ELSE p.parent_equity END)-w.amt)<0.005""")
    # 包括错码但名称明确命中、未知合并口径、无代码的未识别行。已辨认的应收/应付汇总并非资产总计或归母权益。
    con.execute("""CREATE TEMP TABLE relevant AS SELECT w.security_id,w.part,w.term,w.first_day,w.amt,
        e.event_day::DATE AS day,e.before_yuan,e.after_yuan,e.AnnouncementID,e.src_member,e.src_start,
        coalesce(e.state_role='A' AND e.ReportObject=w.obj AND e.AccountingSubjectCode=w.code
          AND matches_subject(w.term,e.AccountingSubject) AND e.CorrectionDescription='1' AND e.SubjectType IN ('1','2')
          AND e.link_status IN ('matched_id','matched_composite') AND e.amount_status IN ('exact','within_display_precision','adjustment_missing')
          AND (e.original_notice_day IS NULL OR e.original_notice_day::DATE=w.first_day)
          AND e.before_yuan IS NOT NULL AND e.after_yuan=w.amt,false) AS ordered
        FROM wanted w JOIN events e ON e.security_id=w.security_id AND e.stated_period::DATE=w.part
        WHERE (e.state_role='A' OR e.state_role IS NULL) AND (e.AccountingSubjectCode=w.code
        OR matches_subject(w.term,e.AccountingSubject)
        OR (nullif(e.AccountingSubjectCode,'') IS NULL AND (e.ReportObject=w.obj OR e.ReportObject IS NULL)
            AND coalesce(e.AccountingSubject,'') NOT IN ('应收票据及应收账款','应付票据及应付账款')))""")
    con.execute("""CREATE TEMP TABLE direction AS SELECT security_id,part,term,day,
        min(src_member||'@'||src_start::VARCHAR) AS locator,min(AnnouncementID) notice
        FROM relevant WHERE day=first_day GROUP BY ALL
        HAVING bool_and(ordered) AND count(distinct(before_yuan,after_yuan))=1 AND count(distinct AnnouncementID)=1""")
    con.execute("""CREATE TEMP TABLE panda_barriers AS SELECT w.security_id,w.part,w.term,p.announced_on::DATE AS day
        FROM wanted w JOIN snapshots p ON p.security_id=w.security_id AND p.report_end::DATE=w.part WHERE NOT coalesce(
          p.stock_code=w.security_id AND p.same_day_rows=1 AND p.balance_check='pass'
          AND p.reported_currency IN ('CNY','unspecified_by_supplier') AND p.reported_unit IN ('元','unspecified_by_supplier')
          AND p.accounting_standard IN ('PRC_CAS','unspecified_by_supplier')
          AND abs((CASE w.term WHEN 'profit' THEN p.net_profit WHEN 'parent_profit' THEN p.parent_profit
                 WHEN 'assets' THEN p.total_assets ELSE p.parent_equity END)-w.amt)<0.005,false)""")
    con.execute("""CREATE TEMP TABLE barriers AS
        SELECT DISTINCT w.security_id,w.part,w.term,e.event_day::DATE AS day FROM wanted w JOIN events e
          ON e.security_id=w.security_id AND (e.stated_period::DATE=w.part OR (e.stated_period IS NULL
            AND try_cast(e.CorrectionYear AS INTEGER)=year(w.part))) WHERE e.state_role='A' OR e.state_role IS NULL
        UNION SELECT DISTINCT w.security_id,w.part,w.term,try_cast(a.DeclareDate AS DATE) FROM wanted w JOIN AEC_FinResAnn a
          ON a.Symbol=left(w.security_id,6) AND list_contains(string_split(a.Accper,','),year(w.part)::VARCHAR)
        UNION FROM panda_barriers""")


def evidence(con):
    # 不受利润表标记牵连的、单独列明本期合并净利润的间接法现金流量表。
    con.execute("""CREATE TEMP TABLE cash_statement AS SELECT f.*,count(*) OVER(PARTITION BY f.Stkcd,f.Accper) n
        FROM FS_Comscfi f SEMI JOIN wanted w ON f.Stkcd=left(w.security_id,6) AND f.Accper::DATE=w.part
        AND w.term='profit' WHERE f.Typrep='A'""")
    con.execute("""CREATE TEMP TABLE sources AS SELECT w.*,w.first_day pub,'clean_indirect_cashflow' route,
        f.src_member||'@'||f.src_start::VARCHAR witness,p.version_id panda_version,p.retrieved_at received_at
        FROM wanted w JOIN cash_statement f ON f.Stkcd=left(w.security_id,6) AND f.Accper::DATE=w.part
        JOIN panda_match p USING(security_id,part,term)
        WHERE w.term='profit' AND f.n=1 AND f.IfCorrect='0' AND coalesce(f.DeclareDate,'')=''
          AND try_cast(f.D000101000 AS DECIMAL(30,2))=w.amt
          AND NOT EXISTS (SELECT 1 FROM events e WHERE e.security_id=w.security_id AND e.stated_period::DATE=w.part
            AND (e.state_role='A' OR e.state_role IS NULL) AND (e.ReportObject='3' OR e.ReportObject IS NULL)
            AND (e.event_day IS NULL OR e.event_day::DATE<=w.first_day))
        UNION ALL SELECT w.*,d.day,'same_day_directed_after',d.notice||'|'||d.locator,p.version_id,p.retrieved_at
          FROM wanted w JOIN direction d USING(security_id,part,term) JOIN panda_match p USING(security_id,part,term)
          WHERE w.term IN ('profit','parent_profit') AND EXISTS (SELECT 1 FROM AEC_FinResAnn a
            WHERE a.AnnouncementID=d.notice AND a.Symbol=left(w.security_id,6) AND a.DeclareDate::DATE=d.day)
            AND NOT EXISTS (SELECT 1 FROM AEC_FinResAnn a WHERE a.Symbol=left(w.security_id,6)
            AND a.DeclareDate::DATE=d.day AND list_contains(string_split(a.Accper,','),year(w.part)::VARCHAR)
            AND a.AnnouncementID IS DISTINCT FROM d.notice)""")
    con.execute("""CREATE TEMP TABLE printed AS
        SELECT z.stock_code AS symbol,z.report_period AS quarter,z.field,z.disclosure_date::DATE AS pub,
               cast(z.amount_cny AS DECIMAL(30,2)) AS amount,
               z.document_sha256 AS doc,z.pdf_page AS page,z."column" AS side,z.pdf_received_at AS received,'archived_filing' AS route
        FROM prior_cells z WHERE z.reason IN ('matched','official_filing_without_supplier_row')
          AND z.issuer_check IN ('labelled_stock_code','prior_confirmed_cover_name') AND z.scope='consolidated'
          AND z.currency='CNY' AND z.accounting_standard='PRC_CAS' AND z.original_unit='元'
          AND NOT coalesce(z.independent_conflict,false) AND nullif(z.evidence_issue,'') IS NULL
          AND z.document_kind IN ('report','corrected_report') AND z.pdf_page>0 AND length(z.document_sha256)=64
          AND ((z.field IN ('net_profit','parent_profit') AND z.period_basis='ytd')
           OR (z.field IN ('total_assets','parent_equity') AND z.period_basis='instant' AND z."column"='current'))
        UNION ALL SELECT symbol,part,term,day::DATE,cast(value AS DECIMAL(30,2)),page_checked.document,page_checked.page,page_checked."column",
               received_at,'targeted_filing' FROM issuer_cells page_checked""")
    con.execute("""INSERT INTO sources SELECT w.*,f.pub,f.route,
        f.doc||'@'||f.page::VARCHAR||'|'||f.side,p.version_id,try_cast(f.received AS TIMESTAMP WITH TIME ZONE)
        FROM wanted w JOIN printed f ON f.symbol=w.security_id AND f.quarter=year(w.part)::VARCHAR||'q'||quarter(w.part)::VARCHAR
        AND f.field=w.panda_field LEFT JOIN panda_match p USING(security_id,part,term)
        WHERE ((f.side='current' AND f.pub=w.first_day) OR (f.side='comparative' AND f.pub>w.first_day))
        AND abs(f.amount-w.amt)<0.005 AND NOT EXISTS (SELECT 1 FROM printed other WHERE
          (other.symbol,other.quarter,other.field,other.pub)=(f.symbol,f.quarter,f.field,f.pub)
          AND abs(other.amount-f.amount)>=0.005)""")
    # 原公告与候选金额不同会阻断所有来源，不能因为间接现金流量表或两家供应商相同而掩盖冲突。
    con.execute("""CREATE TEMP TABLE print_conflicts AS SELECT DISTINCT w.security_id,w.part,w.term,f.pub AS day
        FROM wanted w JOIN printed f ON f.symbol=w.security_id AND f.field=w.panda_field
        AND f.quarter=year(w.part)::VARCHAR||'q'||quarter(w.part)::VARCHAR
        WHERE ((f.side='current' AND f.pub=w.first_day) OR (f.side='comparative' AND f.pub>w.first_day))
        AND abs(f.amount-w.amt)>=0.005""")
    con.execute("""CREATE TEMP TABLE proofs AS SELECT s.*,
        least((SELECT min(b.day) FROM barriers b WHERE (b.security_id,b.part,b.term)=(s.security_id,s.part,s.term) AND b.day>s.pub),
              (SELECT min(b.day) FROM print_conflicts b WHERE (b.security_id,b.part,b.term)=(s.security_id,s.part,s.term) AND b.day>s.pub),
              (SELECT min(f.starts)-1 FROM old_facts f WHERE (f.security_id,f.part,f.term)=(s.security_id,s.part,s.term)
                    AND f.starts>s.pub+1),
              (SELECT min(j.disclosure_date::DATE) FROM journal j WHERE j.security_id=s.security_id AND j.field=s.panda_field
                 AND j.report_period=year(s.part)::VARCHAR||'q'||quarter(s.part)::VARCHAR AND j.disclosure_date::DATE>s.pub),
              (SELECT min(g.day::DATE) FROM guards g WHERE g.security_id=s.security_id AND g.field=s.panda_field
                 AND g.report_period=year(s.part)::VARCHAR||'q'||quarter(s.part)::VARCHAR AND g.day::DATE>s.pub
                 AND nullif(g.field_guard,'') IS NOT NULL)) last_signal_day
        FROM sources s WHERE NOT EXISTS (SELECT 1 FROM barriers b WHERE (b.security_id,b.part,b.term)=(s.security_id,s.part,s.term) AND b.day IS NULL)
          AND NOT EXISTS (SELECT 1 FROM print_conflicts b
                  WHERE (b.security_id,b.part,b.term,b.day)=(s.security_id,s.part,s.term,s.pub))
          AND NOT EXISTS (SELECT 1 FROM panda_barriers b
                  WHERE (b.security_id,b.part,b.term,b.day)=(s.security_id,s.part,s.term,s.pub))
          AND NOT EXISTS (SELECT 1 FROM relevant e WHERE (e.security_id,e.part,e.term)=(s.security_id,s.part,s.term)
                         AND (e.day IS NULL OR (e.day=s.pub AND NOT EXISTS (SELECT 1 FROM direction d WHERE
                           (d.security_id,d.part,d.term,d.day)=(e.security_id,e.part,e.term,e.day)))))
          AND NOT EXISTS (SELECT 1 FROM guards g WHERE g.security_id=s.security_id AND g.field=s.panda_field
                  AND g.report_period=year(s.part)::VARCHAR||'q'||quarter(s.part)::VARCHAR AND g.day::DATE=s.pub
                  AND nullif(g.field_guard,'') IS NOT NULL)
          AND NOT EXISTS (SELECT 1 FROM old_facts f WHERE (f.security_id,f.part,f.term)=(s.security_id,s.part,s.term)
                  AND f.starts=s.pub+1 AND (f.route='same_day_amount_conflict' OR abs(f.amount-s.amt)>=0.005))""")


def build_evidence(settings,filings):
    r = FrozenReader(settings)
    deps = dict(history=read(V4)['history'],financial=read(PROJECT_ROOT/'config/financial_release_v3.json')['core'],
                repair=read(PROJECT_ROOT/'config/financial_repair_release_v2.json')['core'],filings=filings,
                engine=sha256(Path(__file__)),source_rules={n:sha256(Path(__file__).with_name(n+'.py'))
                    for n in ('ml_finance_history','style_coverage_sources')})
    folder = settings.reports/NAME/'evidence'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':3,'memory_limit':'1700MB'}) as con:
            bind_inputs(con,r,deps)
            candidates(con)
            evidence(con)
            path = out/'proofs.parquet'
            save(con,'SELECT DISTINCT * FROM proofs ORDER BY security_id,part,term,pub,route,witness',path)
            n = con.sql('SELECT count(distinct(security_id,part,term)) FROM proofs').fetchall()[0][0]
            if not n:
                raise ValueError('no supported components')
        return dict(proofs=path),dict(verified_keys=n)
    with exclusive_file_lock(settings.state/'ml-profit-v5-evidence.lock'):
        checkpoint(settings,r,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')
