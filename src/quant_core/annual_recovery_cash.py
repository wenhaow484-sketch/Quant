"""Confirm signed, dated corrections to the current YTD denominator for the targeted cash ratio."""
from .ml_complete_queue import bind_ref, read, RELEASE as V9
from .ml_disclosure_evidence import REPAIR
from .ml_disclosure_queue import V4, V6
from .style_coverage_sources import bind


def decide_cash(con):
    con.execute("""CREATE OR REPLACE TEMP TABLE annual_cash_evidence AS WITH candidates AS (
        SELECT t.sid,t.report_period,t.last_signal,e.event_day AS pub,e.original_notice_day,e.after_yuan AS amt,
            e.AnnouncementID,e.ann_locator,e.src_member,e.src_start,p.witness AS earlier_proof,
            a.version_id AS initial_version,b.version_id AS changed_version,b.retrieved_at AS received,
            n.src_member AS native_file,n.src_start AS native_row
        FROM cash_targets t JOIN cash_events e ON e.security_id=t.sid AND e.stated_period=t.report_period
        JOIN cash_original p ON (p.sid,p.part,p.term,p.pub,p.last_day,p.amt)=
            (t.sid,t.report_period,'profit',e.original_notice_day,e.event_day,e.before_yuan)
            AND p.carrier=p.part AND p.template='general_only' AND p.route='original_and_dated_correction'
        JOIN cash_versions a ON a.sid=t.sid AND a.part=t.report_period AND a.pub=e.original_notice_day
            AND a.amt=e.before_yuan AND a.clean AND a.copies=1 AND a.adj=0
        JOIN cash_versions b ON (b.sid,b.part,b.pub)=(t.sid,t.report_period,e.event_day)
            AND b.amt=e.after_yuan AND b.clean AND b.copies=1 AND b.adj=0 AND b.retrieved_at IS NOT NULL
        JOIN cash_native n ON n.Stkcd=left(t.sid,6) AND n.Accper::DATE=t.report_period AND n.B002000000::DECIMAL(32,2)=e.after_yuan
        WHERE e.state_role='A' AND e.statement_scope='consolidated' AND e.ReportObject='2'
          AND e.AccountingSubjectCode='B002000000' AND regexp_full_match(e.AccountingSubject,'([一二三四五六七八九十]+、)?净利润')
          AND e.SubjectType IN ('1','2') AND e.CorrectionDescription='1' AND e.amount_status='exact'
          AND e.link_status IN ('matched_id','matched_composite') AND e.AnnouncementID IS NOT NULL AND e.ann_locator IS NOT NULL
          AND e.before_yuan+e.adjustment_yuan=e.after_yuan AND e.before_yuan<>e.after_yuan
          AND contains(p.witness,a.version_id) AND contains(p.witness,b.version_id)
          AND contains(p.witness,e.src_member||'@'||e.src_start::VARCHAR)
          AND list_contains(string_split(n.DeclareDate,','),e.event_day::VARCHAR)
          AND e.original_notice_day<e.event_day AND e.event_day<t.last_signal),
        checked AS (SELECT p.*,
          least(last_signal,
            (SELECT min(g.event_day) FROM cash_events g WHERE g.security_id=p.sid AND g.event_day>p.pub
                AND (g.stated_period=p.report_period OR g.stated_period IS NULL AND try_cast(g.CorrectionYear AS INT)=year(p.report_period))
                AND (g.AccountingSubjectCode='B002000000' OR nullif(g.AccountingSubjectCode,'') IS NULL)),
            (SELECT min(v.pub) FROM cash_versions v WHERE v.sid=p.sid AND v.part=p.report_period AND v.pub>p.pub
                AND (v.amt IS DISTINCT FROM p.amt OR NOT v.clean OR v.copies<>1)),
            (SELECT min(q.pub) FROM cash_decisions q WHERE (q.sid,q.part,q.term)=(p.sid,p.report_period,'profit')
                AND q.pub>p.pub AND (q.amt<>p.amt OR q.decision<>'accepted')),
            (SELECT min(z.pub) FROM cash_scope z WHERE z.security_id=p.sid AND (z.part=p.report_period OR z.review_period=p.report_period)
                AND z.scope_change AND z.pub>p.pub),
            (SELECT min(g.day::DATE) FROM cash_guards g WHERE g.security_id=p.sid AND g.report_period=year(p.report_period)::VARCHAR
                ||'q'||quarter(p.report_period)::VARCHAR AND g.field='net_profit' AND g.day::DATE>p.pub AND nullif(g.field_guard,'') IS NOT NULL),
            (SELECT min(j.disclosure_date::DATE) FROM cash_journal j WHERE j.security_id=p.sid AND j.report_period=
                year(p.report_period)::VARCHAR||'q'||quarter(p.report_period)::VARCHAR AND j.field='net_profit' AND j.disclosure_date::DATE>p.pub),
            (SELECT min(f.starts-1) FROM cash_facts f WHERE (f.security_id,f.part,f.term)=(p.sid,p.report_period,'profit')
                AND f.starts>p.pub+1),
            (SELECT min(z.pub) FROM cash_notices z WHERE z.sid=p.sid AND z.yr=year(p.report_period) AND z.pub>p.pub)
          ) AS last_day
          FROM candidates p WHERE NOT EXISTS(SELECT 1 FROM cash_scope z WHERE z.security_id=p.sid AND z.scope_change
            AND (z.part=p.report_period OR z.review_period=p.report_period) AND (z.pub IS NULL OR z.pub<=p.pub))
          AND NOT EXISTS(SELECT 1 FROM cash_guards g WHERE g.security_id=p.sid AND g.report_period=year(p.report_period)::VARCHAR
             ||'q'||quarter(p.report_period)::VARCHAR AND g.field='net_profit' AND (g.day IS NULL OR g.day::DATE=p.pub)
             AND nullif(g.field_guard,'') IS NOT NULL)
          AND NOT EXISTS(SELECT 1 FROM cash_journal j WHERE j.security_id=p.sid AND j.report_period=year(p.report_period)::VARCHAR
             ||'q'||quarter(p.report_period)::VARCHAR AND j.field='net_profit' AND (j.disclosure_date IS NULL OR j.disclosure_date::DATE=p.pub)
             AND (j.status IS DISTINCT FROM 'valid' OR j.value::DECIMAL(32,2) IS DISTINCT FROM p.amt))
          AND NOT EXISTS(SELECT 1 FROM cash_facts f WHERE (f.security_id,f.part,f.term)=(p.sid,p.report_period,'profit')
             AND f.starts=p.pub+1 AND (f.route='same_day_amount_conflict' OR f.amount IS NOT NULL AND f.amount<>p.amt))
          AND NOT EXISTS(SELECT 1 FROM cash_events g WHERE g.security_id=p.sid
            AND (g.stated_period=p.report_period OR g.stated_period IS NULL AND try_cast(g.CorrectionYear AS INT)=year(p.report_period))
            AND (g.AccountingSubjectCode='B002000000' OR nullif(g.AccountingSubjectCode,'') IS NULL) AND
            (g.event_day IS NULL OR g.event_day=p.pub AND (g.AnnouncementID IS DISTINCT FROM p.AnnouncementID OR
              CASE WHEN g.AccountingSubjectCode='B002000000' THEN g.after_yuan IS DISTINCT FROM p.amt
              ELSE g.AccountingSubject IS DISTINCT FROM '将重分类进损益的其他综合收益' END)))
          AND NOT EXISTS(SELECT 1 FROM cash_decisions d WHERE (d.sid,d.part,d.term,d.pub)=(p.sid,p.report_period,'profit',p.pub)
            AND (d.amt IS DISTINCT FROM p.amt OR d.decision<>'accepted')))
        SELECT DISTINCT sid,report_period,'cash_net' AS role,report_period AS part,'profit' AS term,
          'general_only' AS template,report_period AS carrier,NULL::VARCHAR AS entity,pub,last_day,amt::DECIMAL(32,2) AS amt,
          'dated_corrected_cumulative_profit' AS route,concat_ws('|',earlier_proof,AnnouncementID,ann_locator,
           native_file||'@'||native_row::VARCHAR,changed_version) AS witness,received::VARCHAR AS received
        FROM checked WHERE last_day>pub""")
    con.execute("""CREATE OR REPLACE TEMP TABLE annual_cash_audit AS SELECT t.*,
       (SELECT count(*) FROM annual_cash_evidence e WHERE (e.sid,e.part)=(t.sid,t.report_period)) accepted_intervals
       FROM cash_targets t""")
    if con.execute("""SELECT count(*) FROM (SELECT sid,part,pub FROM annual_cash_evidence
            GROUP BY 1,2,3 HAVING count(*)>1)""").fetchone()[0]:
        raise ValueError('Conflicting current profit correction evidence')


def cash_proof(con,reader,queue_ref):
    queue=reader.json(queue_ref)
    pins=read(V9)
    hist=reader.json(read(V4)['history'])
    catalog=reader.json(hist['dependencies']['catalog'])
    wide=reader.json(catalog['dependencies']['wide'])
    v9=reader.json(pins['evidence'])
    for name,ref in [('cash_diag',queue['outputs']['pending']),('cash_scope_keys',queue['outputs']['scope']),
                     ('cash_events',catalog['events']),('cash_decisions',v9['outputs']['decisions']),
                     ('cash_original',v9['outputs']['proofs']),('cash_journal',hist['dependencies']['journal']),
                     ('cash_facts',hist['outputs']['facts']),
                     ('cash_guards',reader.json(read(REPAIR)['core'])['outputs']['field_events']),
                     ('cash_scope',reader.json(read(V6)['versions'])['outputs']['comparison_guards'])]:
        bind_ref(con,reader,name,ref)
    bind(con,'cash_fs',[reader.file(v['parquet']) for v in wide['parts']['FS_Comins'].values()])
    bind(con,'cash_notice_source',[reader.file(v['parquet']) for v in wide['parts']['AEC_FinResAnn'].values()])
    bind(con,'cash_ver_source',[reader.file(v['file']) for v in reader.json(v9['dependencies']['financial'])['partitions']])
    con.execute("""CREATE OR REPLACE TEMP TABLE cash_targets AS SELECT security_id sid,report_period,
        min(trade_date::DATE) first_signal,max(trade_date::DATE) last_signal,count(*) source_days,
        count_if(price_volume_valid) eligible_days FROM cash_diag p
        WHERE p.factor='cash_profit' AND p.reason='dated_consolidated_profit_missing' AND EXISTS
        (SELECT 1 FROM cash_scope_keys s WHERE (s.sid,s.carrier)=(p.security_id,p.report_period)) GROUP BY 1,2;
        CREATE OR REPLACE TEMP TABLE cash_native AS FROM cash_fs WHERE Typrep='A' AND Stkcd IN
        (SELECT left(sid,6) FROM cash_targets) QUALIFY count(*) OVER(PARTITION BY Stkcd,Accper)=1;
        CREATE OR REPLACE TEMP TABLE cash_notices AS SELECT DISTINCT t.sid,try_cast(y AS INT) yr,
         try_cast(DeclareDate AS DATE) pub FROM cash_notice_source n JOIN cash_targets t ON n.Symbol=left(t.sid,6),
         unnest(string_split(Accper,',')) years(y);
        CREATE OR REPLACE TEMP TABLE cash_versions AS SELECT security_id sid,report_end::DATE part,announced_on::DATE pub,
        net_profit::DECIMAL(32,2) amt,version_id,retrieved_at,if_adjusted adj,
        count(*) OVER(PARTITION BY security_id,report_end,announced_on) copies,
        (security_id=stock_code AND same_day_contents=1 AND balance_check='pass' AND
         reported_currency IN ('CNY','unspecified_by_supplier') AND reported_unit IN ('元','unspecified_by_supplier')
         AND accounting_standard IN ('PRC_CAS','unspecified_by_supplier') AND
         statement_package='balance_instant_income_and_cashflow_ytd_candidates') IS TRUE clean FROM cash_ver_source v
         WHERE EXISTS(SELECT 1 FROM cash_targets t WHERE t.sid=v.security_id AND t.report_period=v.report_end::DATE)""")
    decide_cash(con)
