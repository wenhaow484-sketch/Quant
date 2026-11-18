"""Original- and revision-specific filing evidence for the frozen V9 profit-gap pilot."""
from datetime import date, datetime
import re

from .financial_disclosure import compact
from .ml_complete_equity_bridge import _receipt_stores
from .ml_complete_field_repairs import verify_printed_cells
from .ml_complete_queue import bind_ref, read
from .ml_disclosure_queue import V4, V6
from .style_coverage_sources import bind


FIELDS={'profit':('net_profit','B002000000'),'parent_profit':('parent_profit','B002000101'),
        'revenue':('revenue','B001101000')}

# Human-read, frozen originals. A brief or hypothetical prior-year effect never supplies a value.
REVIEWED=(
    ('000518.SZ','2021-12-31','2022-06-10','2023-04-27','1213658774',
     '99ef480b2700f66abbcfa0a3af05ac49fd33dd35150dc42d4eecb2e6e9af7e61',
     '1213658773','a95d446deb8b559ec7352c4dcc4f196be0773fa0ec82e40fb10a514820bdcd31',1,
     ('应收款项融资','除上述内容更正外,公司原公告其他内容不变'),'correction_limited_to_receivables_note'),
    ('601900.SH','2021-12-31','2022-08-31','2023-04-28','1213170168',
     '67a25f11a54bffb56a5c954a35622d090353376944c37bee61b2fb8164fe142c',
     '1214474329','5efb38631fe7eef4076688bc7b613c80dfcd4e6da6a7751b1087969863724a7e',1,
     ('本次会计估计变更事项采用未来适用法处理','无需对公司已披露的财务报表进行追溯调整',
      '对以往各年度财务状况和经营成果不会产生影响'),'prospective_estimate_prior_year_unchanged'),
)
ROUNDED_NOTICE=('300128.SZ','2021-09-30','1212625476',
    '6fc1b8f9cb5aae5e57e064540e64c4e6a5f082ad93508aaa5568eef37c3d3196',3)
ANNUALS=(
    ('300368.SZ','2020-12-31','2021-04-21','2021-04-17','2023-04-27','1209757738',
     '4eaa1c4e005e6bb2cad171de52e5a5e5c32b00be16a2a7d72c7a2d258b04b010',7,161,163,187,149),
    ('002167.SZ','2022-12-31','2023-04-18','2023-04-18','2024-04-19','1216441310',
     'e14149f008705df0b0c708a0881c90a187c610208615ac5fb4bbb658d250a67c',6,87,88,103,80),
    ('300301.SZ','2020-12-31','2021-04-27','2021-04-27','2026-07-22','1209818019',
     '90ca257d23cd87fcda9a06023f9d9d891b4d1991d4f6db35c6d3bc380c486ffa',1,61,62,76,54),
)
# Both later carried-forward guard rows refer to the already reviewed June note.
# Keep immutable editions explicit. A different package or field cannot inherit that review.
LATER_518=(
    ('2022-08-20','1e4f4b78f669f34754b5ee805acca3c9da7da666afbd11b033a20e4b8b0c6fae','raw_only','unverified_version'),
    ('2022-10-26','31808cc4075f0c8d257236962259ad547aadfa62fb3fd33eaea5caaab233742e',None,None),
)


def _receipt(reader,stores,did,sha,url):
    for s in stores:
        f=s/'receipts'/did[:2]/(did+'.json')
        if not f.exists():
            continue
        rec=read(f)
        doc=rec.get('document') or {}
        if doc.get('sha256')!=sha or rec['url']!=url:
            continue
        path=reader.file(doc)
        received=rec.get('received')
        # Older caches can carry acquisition time only in the original URL sidecar.
        sidecar=path.with_suffix('.json')
        if sidecar.is_file():
            raw=read(sidecar)
            cached_sha=raw.get('sha256') or (raw.get('document') or {}).get('sha256')
            if cached_sha==sha and raw.get('url')==url:
                received=raw.get('received_at') or raw.get('received') or received
        return path,received
    raise ValueError('Cannot resolve the immutable profit-pilot filing '+did)


def _edition_window(versions,amount,public_day,horizon):
    """Return the first later conflict and the validated supplier versions up to that boundary."""
    if not versions or any(not row[0] for row in versions):
        return None,[]
    groups={}
    for day,value,version,quality in versions:
        groups.setdefault(day,[]).append((value,version,quality))
    first=max((d for d in groups if d<=public_day),default=None)
    if not first:
        return None,[]
    accepted=[]
    for day,group in sorted(groups.items()):
        if day<first:
            continue
        if day>horizon:
            break
        if len(group)!=1 or group[0][0]!=amount or not group[0][1] or group[0][2] is not True:
            return (day,accepted) if day>public_day else (None,[])
        accepted.append(group[0][1])
    return horizon,accepted


def _annual_fields(con,traced):
    import fitz
    for sid,period,pub_s,first,change_s,aid,sha,identity_page,head,page,currency,cas in ANNUALS:
        part,pub,change=map(date.fromisoformat,(period,pub_s,change_s))
        horizon=con.execute('SELECT max(hi) FROM pilot_filing_parts WHERE sid=? AND part=?',[sid,part]).fetchone()[0]
        if not horizon:
            continue
        _,url,day,path,received=traced(sid,aid,sha)
        with fitz.open(path) as doc:
            txt=lambda p:compact(doc[p-1].get_text(sort=True))
            header=txt(head)
            if (day!=pub or not received or not datetime.fromisoformat(received).tzinfo or
                not re.search(r'(?:证券代码|股票代码):?'+sid[:6],txt(identity_page)) or
                not re.search(r'(?:记账本位币|本位币).{0,7}人民币|人民币(?:为|作为)记账本位币',txt(currency)) or
                not re.search(r'(?:执行|遵循|按照)(?:了)?(?:《)?企业会计准则',txt(cas)) or
                '合并利润表' not in header or '单位:元' not in header[header.index('合并利润表'):]):
                raise ValueError('Signed annual statement identity, scale or CAS differs: '+aid)
            for term in ('profit','parent_profit'):
                field,col=FIELDS[term]
                ver=con.execute(f"""SELECT announced_on::DATE,{field}::DECIMAL(32,2),version_id,
                    balance_check='pass' AND same_day_contents=1 AND reported_currency IN ('CNY','unspecified_by_supplier')
                    AND reported_unit IN ('元','unspecified_by_supplier') AND accounting_standard IN ('PRC_CAS','unspecified_by_supplier'),
                    if_adjusted FROM pilot_filing_panda WHERE security_id=? AND stock_code=security_id AND report_end::DATE=?""",
                    [sid,part]).fetchall()
                original=[v for v in ver if v[0]==date.fromisoformat(first) and v[4]==0 and v[3] is True]
                if len(original)!=1:
                    continue
                amount=original[0][1]
                anchor=dict(part=period,term=term,amt=str(amount),page=page,unit='元',side='current')
                if amount is None or not verify_printed_cells(doc,[anchor],part)[0]:
                    continue
                # Each later CSMAR row is admissible only as corroboration. If it differs it
                # must be a dated, subject-specific correction with this exact original amount.
                native=con.execute(f"""SELECT {col}::DECIMAL(32,2),DeclareDate,src_member,src_start FROM pilot_filing_csmar
                                       WHERE Stkcd=? AND Accper=? AND Typrep='A'""",[sid[:6],period]).fetchall()
                if len(native)!=1:
                    continue
                n_amt,n_dates,member,offset=native[0]
                events=con.execute("""SELECT DISTINCT event_day::DATE,try_cast(AmmoutBefore AS DECIMAL(32,2)),
                     try_cast(AmmoutAfter AS DECIMAL(32,2)),src_member,src_start FROM pilot_filing_events
                     WHERE Symbol=? AND stated_period=? AND AccountingSubjectCode=? AND ReportObject='2'""",
                     [sid[:6],part,col]).fetchall()
                paired=[e for e in events if e[:3]==(change,amount,n_amt)]
                if n_amt!=amount and (not paired or change_s not in (n_dates or '').split(',')):
                    continue
                cutoff,ids=_edition_window([v[:4] for v in ver],amount,pub,min(horizon,change))
                if not cutoff:
                    continue
                later=con.execute("""SELECT min(d) FROM (
                    SELECT event_day::DATE d FROM pilot_filing_events WHERE Symbol=? AND
                     (stated_period=? OR stated_period IS NULL AND try_cast(CorrectionYear AS INT)=year(?::DATE))
                     AND (AccountingSubjectCode=? OR nullif(AccountingSubjectCode,'') IS NULL)
                    UNION SELECT pub FROM pilot_filing_scope WHERE security_id=? AND (part=? OR review_period=?)
                     AND (scope_change OR ?='parent_profit')
                    UNION SELECT pub FROM pilot_filing_v9_decisions WHERE sid=? AND part=? AND term=? AND amt<>?
                ) z WHERE d>?""",[sid[:6],part,part,col,sid,part,part,term,sid,part,term,amount,pub]).fetchone()[0]
                if later:
                    cutoff=min(cutoff,later)
                route='original_annual_named_issuer_cny'
                csmar=f'{member}@{offset}'+''.join(f'|AEC={e[3]}@{e[4]}' for e in sorted(paired))
                witness=f'{sha}@{page}|id={identity_page}|head={head}|currency={currency}|cas={cas}|{route}|{csmar}'
                con.execute('INSERT INTO pilot_filing_intervals VALUES ('+','.join('?' for _ in range(18))+')',
                  [sid,part,term,pub,cutoff,amount,route,witness,received,url,sha,page,
                   None,None,None,None,'|'.join(ids),csmar])
                con.execute('INSERT INTO pilot_filing_checks VALUES (?,?,?,?,?,?,?,?,?)',
                            [sid,part,term,pub,'annual_original_rechecked',url,sha,page,received])


def apply_interval_guards(con):
    """Inspect every later blocked source on the candidate field before exposing its interval."""
    con.execute("""CREATE OR REPLACE TEMP TABLE pilot_known_comparative_receipts(
           day DATE,version VARCHAR,action VARCHAR,status VARCHAR)""")
    con.executemany('INSERT INTO pilot_known_comparative_receipts VALUES (?,?,?,?)',LATER_518)
    con.execute("""CREATE OR REPLACE TEMP VIEW pilot_interval_keys AS SELECT *,
        year(part)::VARCHAR||'q'||quarter(part)::VARCHAR period_key,
        CASE term WHEN 'profit' THEN 'net_profit' WHEN 'parent_profit' THEN 'parent_profit' ELSE 'revenue' END field,
        CASE term WHEN 'profit' THEN 'B002000000' WHEN 'parent_profit' THEN 'B002000101' ELSE 'B001101000' END subject_code
        FROM pilot_filing_intervals;
        CREATE OR REPLACE TEMP TABLE pilot_positive_receipts AS SELECT i.sid,i.part,i.term,i.pub,i.amt,i.witness,
           v.day,v.version,v.action,v.status
        FROM pilot_interval_keys i JOIN pilot_known_comparative_receipts v ON v.day>i.pub AND v.day<=i.last_day
        JOIN pilot_filing_panda p ON p.security_id=i.sid AND p.stock_code=i.sid AND p.report_end::DATE=i.part
            AND p.announced_on::DATE=v.day
        WHERE i.sid='000518.SZ' AND i.term='profit' AND i.part=DATE '2021-12-31' AND i.pub=DATE '2022-06-10'
          AND i.route='correction_limited_to_receivables_note'
          AND i.report_sha='99ef480b2700f66abbcfa0a3af05ac49fd33dd35150dc42d4eecb2e6e9af7e61'
          AND i.notice_sha='a95d446deb8b559ec7352c4dcc4f196be0773fa0ec82e40fb10a514820bdcd31'
          AND i.pdf_page=61 AND i.notice_page=1 AND p.version_id=v.version AND p.if_adjusted=1
          AND p.net_profit::DECIMAL(32,2)=i.amt AND p.same_day_contents=1 AND p.balance_check='pass'
          AND p.reported_currency IN ('CNY','unspecified_by_supplier') AND p.reported_unit IN ('元','unspecified_by_supplier')
          AND p.accounting_standard IN ('PRC_CAS','unspecified_by_supplier')
          AND NOT EXISTS(SELECT 1 FROM pilot_filing_panda x WHERE x.security_id=i.sid AND x.report_end::DATE=i.part
              AND x.announced_on::DATE=v.day GROUP BY x.security_id HAVING count(*)<>1);
        CREATE OR REPLACE TEMP TABLE pilot_later_guards AS SELECT i.sid,i.part,i.term,i.pub,i.witness,g.day,
            g.field_guard detail,v.version,coalesce(
                g.field_guard='unresolved_correction_notice' AND g.v1_guard=g.field_guard
                AND nullif(g.repair_guard,'') IS NULL AND g.security_id=g.stock_code AND g.native_value::DECIMAL(32,2)=i.amt
                AND g.supplier_versions=[v.version] AND g.supplier_flags=[1] AND g.balance_ok AND g.recognized AND g.supported
                AND NOT g.bad_date AND NOT g.same_day_conflict AND NOT g.partial AND g.strict_action IS NOT DISTINCT FROM v.action
                AND g.strict_status IS NOT DISTINCT FROM v.status AND v.version IS NOT NULL,false) resolved
        FROM pilot_interval_keys i JOIN pilot_filing_guards g ON (g.security_id,g.report_period,g.field)=(i.sid,i.period_key,i.field)
            AND (g.day IS NULL OR g.day>i.pub AND g.day<=i.last_day) AND nullif(g.field_guard,'') IS NOT NULL
        LEFT JOIN pilot_positive_receipts v ON (v.sid,v.part,v.term,v.pub,v.witness,v.day)=(i.sid,i.part,i.term,i.pub,i.witness,g.day);
        CREATE OR REPLACE TEMP TABLE pilot_filing_interval_guards AS
        WITH checks AS (
            SELECT sid,part,term,pub,witness,day,'field_guard' AS source_kind,detail,version,resolved FROM pilot_later_guards
            UNION ALL SELECT i.sid,i.part,i.term,i.pub,i.witness,j.disclosure_date::DATE,'journal',j.status,v.version,
                coalesce(v.version IS NOT NULL AND j.action='raw_only' AND j.status='unverified_version'
                    AND v.action=j.action AND v.status=j.status AND j.value IS NULL AND j.evidence_version IS NULL
                    AND j.source IS NULL AND EXISTS(SELECT 1 FROM pilot_later_guards g WHERE
                    (g.sid,g.part,g.term,g.pub,g.witness,g.day,g.version)=(v.sid,v.part,v.term,v.pub,v.witness,v.day,v.version)
                    AND g.resolved),false)
            FROM pilot_interval_keys i JOIN pilot_filing_journal j ON
                (j.security_id,j.report_period,j.field)=(i.sid,i.period_key,i.field)
                AND (j.disclosure_date IS NULL OR j.disclosure_date::DATE>i.pub AND j.disclosure_date::DATE<=i.last_day)
                AND (j.status IS DISTINCT FROM 'valid' OR j.value::DECIMAL(32,2) IS DISTINCT FROM i.amt)
            LEFT JOIN pilot_positive_receipts v ON (v.sid,v.part,v.term,v.pub,v.witness,v.day)=
                (i.sid,i.part,i.term,i.pub,i.witness,j.disclosure_date::DATE)
            UNION ALL SELECT DISTINCT i.sid,i.part,i.term,i.pub,i.witness,e.event_day,'issuer_event',e.Title,NULL,false
            FROM pilot_interval_keys i JOIN pilot_filing_events e ON e.security_id=i.sid AND
               (e.stated_period=i.part OR e.stated_period IS NULL AND
                (try_cast(e.CorrectionYear AS INT)=year(i.part) OR try_cast(e.CorrectionYear AS INT) IS NULL))
               AND (e.AccountingSubjectCode=i.subject_code OR nullif(e.AccountingSubjectCode,'') IS NULL)
               AND (e.event_day IS NULL OR e.event_day>i.pub AND e.event_day<=i.last_day)
            UNION ALL SELECT DISTINCT i.sid,i.part,i.term,i.pub,i.witness,r.day,'revised_filing',r.url,NULL,false
            FROM pilot_interval_keys i JOIN pilot_directory_revisions r ON r.sid=i.sid AND r.part=i.part
                AND (r.day IS NULL OR r.day>i.pub AND r.day<=i.last_day)
            UNION ALL SELECT DISTINCT i.sid,i.part,i.term,i.pub,i.witness,s.pub,'comparison_scope',s.document,NULL,false
            FROM pilot_interval_keys i JOIN pilot_filing_scope s ON s.security_id=i.sid AND (s.part=i.part OR s.review_period=i.part)
                AND (s.scope_change OR i.term='parent_profit') AND (s.pub IS NULL OR s.pub>i.pub AND s.pub<=i.last_day))
        SELECT c.*,i.report_sha,i.pdf_page,i.notice_sha,i.notice_page,i.amt,i.last_day original_last_day,
            CASE WHEN c.resolved THEN 'confirmed_original_notice' WHEN c.day IS NULL THEN 'blocked_undated'
            ELSE 'stop_on_publication' END AS action FROM checks c
        JOIN pilot_interval_keys i USING (sid,part,term,pub,witness)""")
    con.execute("""DELETE FROM pilot_filing_intervals i WHERE EXISTS(SELECT 1 FROM pilot_filing_interval_guards b
           WHERE (b.sid,b.part,b.term,b.pub,b.witness)=(i.sid,i.part,i.term,i.pub,i.witness)
           AND b.action='blocked_undated');
        UPDATE pilot_filing_intervals i SET last_day=least(i.last_day,b.until_day) FROM (
           SELECT sid,part,term,pub,witness,min(day) until_day FROM pilot_filing_interval_guards
           WHERE action='stop_on_publication' GROUP BY ALL) b
        WHERE (b.sid,b.part,b.term,b.pub,b.witness)=(i.sid,i.part,i.term,i.pub,i.witness)""")


def audit_pilot_filings(con,reader,pins):
    """Use pilot_selection(security_id, report_period, lo, hi) built by profit_pilot_queue.

    pilot_filing_intervals contains (pub,last_day] CNY field observations. The pilot
    projection must still validate other TTM components and existing financial guards.
    The trace and field inventories cover every selected carrier, including rejected ones.
    """
    import fitz
    filing=reader.json(pins['filings']);evidence=reader.json(pins['evidence'])
    for key in ('cells','traces','links'):
        bind_ref(con,reader,'pilot_filing_'+key,filing['outputs'][key])
    for key in ('proofs','decisions'):
        bind_ref(con,reader,'pilot_filing_v9_'+key,evidence['outputs'][key])
    con.execute("""CREATE OR REPLACE TEMP TABLE pilot_filing_parts AS SELECT DISTINCT security_id sid,
        report_period AS main,lo::DATE lo,hi::DATE hi,x.part::DATE part FROM pilot_selection,
        unnest(CASE WHEN month(report_period)=12 THEN [report_period] ELSE [report_period,
            make_date(year(report_period)-1,12,31),last_day(report_period-INTERVAL '1 year')::DATE] END) x(part);
        CREATE OR REPLACE TEMP TABLE pilot_filing_trace_review AS
        SELECT DISTINCT p.sid,p.main,p.part,l.term,t.id,t.pub,t.url,t.sha,t.status,t.error,t.pub<p.hi available_in_window
        FROM pilot_filing_parts p JOIN pilot_filing_links l ON l.stock_code=p.sid AND l.part=p.part
          AND l.term IN ('revenue','parent_profit','profit')
        JOIN pilot_filing_traces t ON t.id=l.id AND t.sid=p.sid;
        CREATE OR REPLACE TEMP TABLE pilot_filing_field_review AS
        SELECT DISTINCT p.sid,p.main,p.part,c.term,c.pub,c.amt,c.carrier,c.route,c.witness,
            c.received,t.url,t.sha,c.doc_id,d.decision prior_decision,f.last_day,
            CASE WHEN d.decision IS NULL THEN 'not_in_v9_candidates'
                 WHEN d.decision<>'accepted' THEN d.decision WHEN f.sid IS NULL THEN 'same_day_other_witness'
                 WHEN f.last_day IS NOT NULL AND f.last_day<p.lo THEN 'expired_before_pilot'
                 ELSE 'v9_accepted_interval' END AS outcome
        FROM pilot_filing_parts p JOIN pilot_filing_cells c ON (c.sid,c.part)=(p.sid,p.part) AND c.pub<p.hi
            AND c.term IN ('revenue','parent_profit','profit')
        JOIN pilot_filing_traces t ON t.id=c.doc_id AND t.sid=c.sid AND t.pub=c.pub AND t.sha=split_part(c.witness,'@',1)
        LEFT JOIN pilot_filing_v9_decisions d ON (d.sid,d.part,d.pub,d.term,d.amt,d.route,d.witness)=
              (c.sid,c.part,c.pub,c.term,c.amt,c.route,c.witness)
        LEFT JOIN pilot_filing_v9_proofs f ON (f.sid,f.part,f.pub,f.term,f.amt,f.template)=
              (c.sid,c.part,c.pub,c.term,c.amt,c.template)""")
    schema="""sid VARCHAR,part DATE,term VARCHAR,pub DATE,last_day DATE,amt DECIMAL(32,2),route VARCHAR,
        witness VARCHAR,received VARCHAR,report_url VARCHAR,report_sha VARCHAR,pdf_page INTEGER,
        notice_url VARCHAR,notice_sha VARCHAR,notice_page INTEGER,notice_received VARCHAR,
        panda_versions VARCHAR,csmar_witness VARCHAR"""
    con.execute('CREATE OR REPLACE TEMP TABLE pilot_filing_intervals('+schema+')')
    con.execute("""CREATE OR REPLACE TEMP TABLE pilot_filing_checks(sid VARCHAR,part DATE,term VARCHAR,pub DATE,
        outcome VARCHAR,url VARCHAR,sha VARCHAR,page INTEGER,received VARCHAR)""")
    catalog=reader.json(reader.json(read(V4)['history'])['dependencies']['catalog'])
    wide=reader.json(catalog['dependencies']['wide'])
    bind(con,'pilot_filing_csmar',[reader.file(v['parquet']) for v in wide['parts']['FS_Comins'].values()])
    bind(con,'pilot_filing_panda',[reader.file(v['file']) for v in reader.json(
         evidence['dependencies']['financial'])['partitions']])
    bind_ref(con,reader,'pilot_filing_events',catalog['events'])
    bind_ref(con,reader,'pilot_filing_journal',reader.json(read(V4)['history'])['dependencies']['journal'])
    from .ml_disclosure_evidence import REPAIR
    bind_ref(con,reader,'pilot_filing_guards',reader.json(read(REPAIR)['core'])['outputs']['field_events'])
    bind_ref(con,reader,'pilot_filing_scope',reader.json(read(V6)['versions'])['outputs']['comparison_guards'])
    stores=_receipt_stores(reader,pins,filing)

    def traced(sid,aid,sha):
        records=con.execute("""SELECT id,url,pub FROM pilot_filing_traces WHERE sid=? AND sha=?
             AND ends_with(url,?)""",[sid,sha,'/'+aid+'.PDF']).fetchall()
        if len(records)!=1:
            raise ValueError('Ambiguous or missing archived pilot original: '+aid)
        did,url,public=records[0];path,received=_receipt(reader,stores,did,sha,url)
        return did,url,public,path,received

    for sid,part_s,day_s,through_s,report_id,report_sha,notice_id,notice_sha,pn,phrases,route in REVIEWED:
        part,day,through=map(date.fromisoformat,(part_s,day_s,through_s))
        if not con.execute("SELECT count(*) FROM pilot_filing_parts WHERE sid=? AND part=?",[sid,part]).fetchone()[0]:
            continue
        did,rurl,rpub,rpath,rreceived=traced(sid,report_id,report_sha)
        _,nurl,npub,npath,nreceived=traced(sid,notice_id,notice_sha)
        with fitz.open(npath) as n:
            text=compact(n[pn-1].get_text(sort=True))
        if npub!=day or rpub>day or any(compact(phrase) not in text for phrase in phrases):
            raise ValueError('Signed pilot notice or publication date has changed')
        if not rreceived or not nreceived or not datetime.fromisoformat(rreceived).tzinfo or not datetime.fromisoformat(nreceived).tzinfo:
            raise ValueError('Missing verified receipt time')
        with fitz.open(rpath) as doc:
            for term,(field,col) in FIELDS.items():
                vals=con.execute("""SELECT DISTINCT amt,witness FROM pilot_filing_cells WHERE sid=? AND doc_id=?
                    AND part=? AND carrier=part AND term=? AND route='printed_current' AND template='general_only'
                    AND entity IS NULL AND pub=?""",[sid,did,part,term,rpub]).fetchall()
                valid=set()
                for amt,wit in vals:
                    loc,*basis=wit.split('|')
                    if loc.split('@')[0]!=report_sha or basis[:3]!=['元','consolidated','ytd']:
                        continue
                    page=int(loc.split('@')[1])
                    source=dict(term=term,page=page,part=part_s,amt=str(amt),unit='元',scope='consolidated',side='current')
                    if verify_printed_cells(doc,[source],part)[0]:
                        valid.add((amt,page))
                def checked(reason):
                    con.execute('INSERT INTO pilot_filing_checks VALUES (?,?,?,?,?,?,?,?,?)',
                                [sid,part,term,day,reason,nurl,notice_sha,pn,nreceived])
                if len(valid)!=1:
                    checked('statement_field_or_column_unresolved')
                    continue
                amount,page=valid.pop()
                native=con.execute(f"""SELECT {col}::DECIMAL(32,2),src_member,src_start FROM pilot_filing_csmar
                    WHERE Stkcd=? AND Accper=? AND Typrep='A'""",[sid[:6],part_s]).fetchall()
                if len(native)!=1 or native[0][0]!=amount:
                    checked('provider_or_version_disagrees')
                    continue
                versions=con.execute(f"""SELECT announced_on::DATE,{field}::DECIMAL(32,2),version_id,
                     balance_check='pass' AND same_day_contents=1 AND reported_unit IN ('元','unspecified_by_supplier')
                     AND reported_currency IN ('CNY','unspecified_by_supplier') AND
                     accounting_standard IN ('PRC_CAS','unspecified_by_supplier') FROM pilot_filing_panda
                     WHERE security_id=? AND stock_code=security_id AND report_end::DATE=?""",[sid,part]).fetchall()
                cutoff,editions=_edition_window(versions,amount,day,through)
                if not cutoff:
                    checked('no_compatible_original_supplier_package')
                    continue
                # Only the signed, pinned notice has been reviewed. Any subsequent event for
                # this field, undifferentiated period correction, or ownership/scope change closes it.
                bounds=con.execute("""SELECT day FROM (
                    SELECT DISTINCT event_day::DATE AS day FROM pilot_filing_events WHERE Symbol=?
                        AND (stated_period=? OR stated_period IS NULL AND try_cast(CorrectionYear AS INT)=year(?::DATE))
                        AND (AccountingSubjectCode=? OR nullif(AccountingSubjectCode,'') IS NULL)
                    UNION SELECT pub FROM pilot_filing_scope WHERE security_id=? AND (part=? OR review_period=?)
                        AND (scope_change OR ?='parent_profit')
                    UNION SELECT pub FROM pilot_filing_v9_decisions WHERE sid=? AND part=? AND term=? AND amt<>?
                    ) b WHERE day IS NULL OR day>?""",[sid[:6],part,part,col,sid,part,part,term,sid,part,term,amount,day]).fetchall()
                if any(d is None for d, in bounds):
                    checked('undated_event')
                    continue
                cutoff=min([cutoff]+[d for d, in bounds])
                csmar=f'{native[0][1]}@{native[0][2]}'
                witness=f'{report_sha}@{page}|{notice_sha}@{pn}|{route}|{csmar}'
                con.execute('INSERT INTO pilot_filing_intervals VALUES ('+','.join('?' for _ in range(18))+')',
                  [sid,part,term,day,cutoff,amount,route,witness,rreceived,rurl,report_sha,page,
                   nurl,notice_sha,pn,nreceived,'|'.join(editions),csmar])
                checked('signed_prior_field_confirmed')

    sid,part,aid,sha,page=ROUNDED_NOTICE
    if con.execute('SELECT count(*) FROM pilot_filing_parts WHERE sid=? AND part=?',[sid,part]).fetchone()[0]:
        _,url,pub,path,received=traced(sid,aid,sha)
        with fitz.open(path) as doc:
            txt=compact(doc[page-1].get_text(sort=True))
        if not all(x in txt for x in ('合并利润表','单位:万元','83,093.71','66,046.40','其他数据无影响')):
            raise ValueError('The reviewed rounded comparative notice changed')
        con.execute('INSERT INTO pilot_filing_checks VALUES (?,?,?,?,?,?,?,?,?)',
                    [sid,part,'revenue',pub,'rounded_comparison_not_exact_cny',url,sha,page,received])
    _annual_fields(con,traced)
    from .ml_complete_filings import quarter_end
    from .ml_disclosure_evidence import public_rows
    from .financial_filing_campaign import date_evidence
    directory=reader.json(reader.json(pins['directory'])['outputs']['directory'])['documents']
    public_rows(con,[(x['symbol'],quarter_end(x['quarter']),x['announced_on'],x['url']) for x in directory
                     if x.get('quarter') and x.get('kind') in ('corrected_report','correction_notice') and date_evidence(x)],
                'pilot_directory_revisions',dict(sid='VARCHAR',part='DATE',day='DATE',url='VARCHAR'))
    apply_interval_guards(con)
    con.execute("""CREATE OR REPLACE TEMP TABLE pilot_filing_candidates AS
        SELECT sid,part,term,pub,amt,part AS carrier,'general_only' AS template,NULL::VARCHAR entity,
            'printed_pilot_'||route AS route,witness,greatest(received,notice_received) received,last_day AS cutoff
        FROM pilot_filing_intervals;
        CREATE OR REPLACE TEMP TABLE pilot_filing_resolved_guards AS
        SELECT c.*,g.field_guard,g.v1_guard,j.status AS journal_status,j.action AS journal_action
        FROM pilot_filing_candidates c JOIN pilot_filing_intervals x USING(sid,part,term,pub,amt,witness)
        JOIN pilot_filing_guards g ON g.security_id=c.sid AND g.stock_code IS NULL AND g.day=c.pub
            AND g.report_period=year(c.part)::VARCHAR||'q'||quarter(c.part)::VARCHAR AND g.field='net_profit'
        JOIN pilot_filing_journal j ON j.security_id=g.security_id AND j.report_period=g.report_period
            AND j.field=g.field AND j.disclosure_date=g.day
        WHERE c.sid='000518.SZ' AND c.term='profit' AND c.part=DATE '2021-12-31'
            AND c.pub=DATE '2022-06-10' AND c.route='printed_pilot_correction_limited_to_receivables_note'
            AND x.notice_sha='a95d446deb8b559ec7352c4dcc4f196be0773fa0ec82e40fb10a514820bdcd31'
            AND x.report_sha='99ef480b2700f66abbcfa0a3af05ac49fd33dd35150dc42d4eecb2e6e9af7e61'
            AND g.field_guard='unresolved_correction_notice' AND g.v1_guard=g.field_guard
            AND nullif(g.repair_guard,'') IS NULL AND g.strict_status=g.field_guard
            AND g.strict_action='quarantined' AND g.supplier_versions IS NULL AND g.supplier_flags IS NULL
            AND g.native_value IS NULL
            AND j.status=g.field_guard AND j.action='quarantined' AND j.value IS NULL
            AND NOT EXISTS (SELECT 1 FROM pilot_filing_guards a WHERE a.security_id=g.security_id
                AND a.report_period=g.report_period AND a.field=g.field AND a.day=g.day
                AND nullif(a.field_guard,'') IS NOT NULL AND (a.field_guard IS DISTINCT FROM g.field_guard
                   OR a.v1_guard IS DISTINCT FROM g.v1_guard OR nullif(a.repair_guard,'') IS NOT NULL
                   OR a.strict_status IS DISTINCT FROM g.strict_status OR a.strict_action IS DISTINCT FROM g.strict_action
                   OR a.stock_code IS NOT NULL OR a.supplier_versions IS NOT NULL OR a.supplier_flags IS NOT NULL
                   OR a.native_value IS NOT NULL))
            AND NOT EXISTS (SELECT 1 FROM pilot_filing_journal a WHERE a.security_id=j.security_id AND a.field=j.field
                AND a.report_period=j.report_period AND a.disclosure_date=j.disclosure_date
                AND (a.status IS DISTINCT FROM j.status OR a.action IS DISTINCT FROM j.action OR a.value IS NOT NULL));
        CREATE OR REPLACE TEMP TABLE filing_approved_fy AS
        SELECT sid,part,term,pub,last_day,amt,'printed_pilot_'||route route,witness
        FROM pilot_filing_intervals i WHERE term IN ('profit','parent_profit') AND month(part)=12
          AND (NOT EXISTS (SELECT 1 FROM pilot_filing_guards g WHERE g.security_id=i.sid AND g.day=i.pub
               AND g.report_period=year(i.part)::VARCHAR||'q4'
               AND g.field=CASE i.term WHEN 'profit' THEN 'net_profit' ELSE 'parent_profit' END
               AND nullif(g.field_guard,'') IS NOT NULL)
               OR EXISTS (SELECT 1 FROM pilot_filing_resolved_guards v WHERE
                  (v.sid,v.part,v.term,v.pub,v.amt,v.witness)=(i.sid,i.part,i.term,i.pub,i.amt,i.witness)))
          AND (NOT EXISTS (SELECT 1 FROM pilot_filing_journal j WHERE j.security_id=i.sid AND j.disclosure_date=i.pub
               AND j.report_period=year(i.part)::VARCHAR||'q4'
               AND j.field=CASE i.term WHEN 'profit' THEN 'net_profit' ELSE 'parent_profit' END
               AND (j.status<>'valid' OR j.value::DECIMAL(32,2) IS DISTINCT FROM i.amt))
               OR EXISTS (SELECT 1 FROM pilot_filing_resolved_guards v WHERE
                  (v.sid,v.part,v.term,v.pub,v.amt,v.witness)=(i.sid,i.part,i.term,i.pub,i.amt,i.witness)))""")
    return con.execute('SELECT count(*) FROM pilot_filing_intervals').fetchone()[0]
