"""Time-bounded companion evidence for the frozen annual-report cohort."""
from collections import defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path
import re

import duckdb

from .annual_recovery_queue import NAME
from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .financial_disclosure import HEADING, compact
from .financial_filing_campaign import date_evidence
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_equity_bridge import _receipt_stores
from .ml_complete_field_repairs import _check_cell, _layout
from .ml_complete_filings import FIELD_TERM, extract_report, quarter_end
from .ml_complete_print import SCALE
from .ml_complete_queue import RELEASE, bind_ref, read
from .ml_disclosure_evidence import public_rows
from .ml_disclosure_queue import V4
from .profit_pilot_filings import _receipt
from .profit_pilot_structured import _version_gates
from .published_experiments import PublicationReader
from .style_coverage_sources import bind
from .style_panel import save

ROLES = {
    'income': ('revenue', 'revenue_ytd_cny'), 'income_py': ('revenue', 'prior_revenue_ytd_cny'),
    'equity': ('parent_equity', 'parent_equity_end_cny'), 'equity_py': ('parent_equity', 'parent_equity_prior_end_cny'),
    'assets': ('assets', 'assets_end_cny'), 'assets_py': ('assets', 'assets_prior_end_cny')}
DIRECT = 'printed_annual_companion_statement'
LATER = 'annual_companion_original_and_later_same_period_package'
REISSUED = 'printed_annual_companion_reissued_unchanged_column'
COLUMNS = 'sid,report_period,role,part,term,template,carrier,entity,pub,last_day,amt,route,witness,received'
REPORT = re.compile(r'摘要|英文|英语|翻译|取消|作废|撤回|关于')
UNIT = re.compile(r'(?:金额)?单位[:：]?(?:均为|为)?(?:人民币)?(百万元|万元|千元|元)')
TABLE = {'revenue':'利润表','assets':'资产负债表','parent_equity':'资产负债表'}


def _scope(c, reader, queue, pins):
    bind_ref(c,reader,'queued',queue['outputs']['scope'])
    c.execute("""CREATE TEMP TABLE scope AS SELECT DISTINCT sid,part fy,carrier report_period FROM queued""")
    if c.execute('SELECT count(DISTINCT sid),count(DISTINCT(sid,fy)),count(*) FROM scope').fetchone()!=(170,196,486):
        raise ValueError('Unexpected annual companion cohort')
    c.execute("""CREATE TEMP TABLE ledger(sid VARCHAR,report_period DATE,fy DATE,template VARCHAR,role VARCHAR,
        term VARCHAR,part DATE,amt DECIMAL(32,2),days BIGINT,eligible_days BIGINT,lo DATE,hi DATE,clock DATE,month VARCHAR,
        signal_days DATE[],valid_days BOOLEAN[])""")
    slots=','.join(f"('{role}','{term}',f.{field})" for role,(term,field) in ROLES.items())
    for month,ref in sorted(reader.json(pins['panel'])['months'].items()):
        bind_ref(c,reader,'financial',reader.json(ref)['outputs']['financial_inputs'])
        c.execute(f"""INSERT INTO ledger SELECT s.sid,s.report_period,s.fy,f.kind,v.role,v.term,
            CASE WHEN ends_with(v.role,'_py') THEN last_day(s.report_period-INTERVAL '1 year') ELSE s.report_period END,
            v.amount::DECIMAL(32,2),count(*),count_if(f.price_volume_valid),min(f.trade_date::DATE),max(f.trade_date::DATE),
            f.first_disclosure::DATE,?,list(f.trade_date::DATE ORDER BY f.trade_date),
            list(f.price_volume_valid ORDER BY f.trade_date) FROM financial f JOIN scope s ON (f.security_id,f.report_period)=(s.sid,s.report_period)
            CROSS JOIN LATERAL (VALUES {slots}) v(role,term,amount)
            WHERE f.first_disclosure<f.trade_date::DATE AND f.trade_date::DATE-f.report_period BETWEEN 0 AND 250
            GROUP BY 1,2,3,4,5,6,7,8,13""",[month])
    c.execute("""CREATE TEMP TABLE need AS SELECT sid,report_period,fy,template,role,term,part,min(lo) lo,max(hi) hi,
        sum(days)::BIGINT AS days,sum(eligible_days)::BIGINT AS eligible_days FROM ledger WHERE amt IS NULL GROUP BY ALL""")


def _sources(c,reader,pins):
    e=reader.json(pins['evidence'])
    h=reader.json(read(V4)['history'])
    cat=reader.json(h['dependencies']['catalog'])
    wide=reader.json(cat['dependencies']['wide'])
    for name,ref in [('structured_decisions',e['outputs']['decisions']),('structured_dates',e['outputs']['main_dates']),
                     ('structured_events',cat['events']),('v9_proof',e['outputs']['proofs'])]:
        bind_ref(c,reader,name,ref)
    for name,table in [('cinc','FS_Comins'),('cbal','FS_Combas')]:
        bind(c,name,[reader.file(x['parquet']) for x in wide['parts'][table].values()])
    bind(c,'structured_versions_source',[reader.file(x['file']) for x in reader.json(e['dependencies']['financial'])['partitions']])
    c.execute("""CREATE TEMP TABLE native AS WITH n AS (
        SELECT Stkcd sid,Accper::DATE part,'revenue' term,B001101000::DECIMAL(32,2) amt,IfCorrect flag,
        DeclareDate declared,src_member,src_start FROM cinc WHERE Typrep='A'
        UNION ALL SELECT Stkcd,Accper::DATE,x.term,x.amt::DECIMAL(32,2),IfCorrect,DeclareDate,src_member,src_start
        FROM cbal CROSS JOIN LATERAL (VALUES ('assets',A001000000),('parent_equity',A003100000)) x(term,amt) WHERE Typrep='A')
        SELECT * FROM n WHERE sid IN (SELECT left(sid,6) FROM scope) QUALIFY count(*) OVER(PARTITION BY sid,part,term)=1;
        CREATE TEMP TABLE editions AS WITH raw AS (SELECT *,count(*) OVER(PARTITION BY security_id,report_end,announced_on) copies
        FROM structured_versions_source WHERE security_id IN (SELECT sid FROM scope))
        SELECT security_id sid,report_end::DATE part,announced_on::DATE pub,if_adjusted adj,version_id,retrieved_at::VARCHAR received,
        x.term,x.amt::DECIMAL(32,2) amt,(security_id=stock_code AND copies=1 AND same_day_contents=1 AND balance_check='pass'
        AND statement_package='balance_instant_income_and_cashflow_ytd_candidates' AND reported_currency IN ('CNY','unspecified_by_supplier')
        AND reported_unit IN ('元','unspecified_by_supplier') AND accounting_standard IN ('PRC_CAS','unspecified_by_supplier')
        ) IS TRUE clean FROM raw
        CROSS JOIN LATERAL (VALUES ('assets',total_assets),('parent_equity',parent_equity),('revenue',revenue)) x(term,amt);
        CREATE TEMP TABLE main_clocks AS SELECT symbol,period,min(pub) pub FROM structured_dates
        WHERE NOT starts_with(member,'IPO|') GROUP BY 1,2""")
    f=reader.json(pins['filings'])
    for name in ('traces','cells'):
        bind_ref(c,reader,name,f['outputs'][name])
    return f


def _reconcile(c):
    # Compare only a unique native original edition, or a unique explicitly dated latest correction.
    c.execute("""CREATE TEMP TABLE same_clock AS SELECT p.sid,p.part,p.pub,p.term,p.amt panda_amt,n.amt native_amt,p.version_id,
        n.src_member,n.src_start FROM editions p JOIN native n ON n.sid=left(p.sid,6) AND n.part=p.part AND n.term=p.term
        JOIN main_clocks m ON m.symbol=n.sid AND m.period=n.part WHERE p.clean AND p.adj=0 AND p.amt IS NOT NULL
        AND n.amt IS NOT NULL AND (p.pub=m.pub AND n.flag='0' AND nullif(trim(n.declared),'') IS NULL
        OR n.flag='1' AND p.pub=(SELECT max(try_cast(trim(d) AS DATE)) FROM unnest(string_split(n.declared,',')) x(d))
        AND NOT EXISTS(SELECT 1 FROM unnest(string_split(n.declared,',')) x(d) WHERE try_cast(trim(d) AS DATE) IS NULL));
        CREATE TEMP TABLE daily AS SELECT * EXCLUDE(days,eligible_days,lo,hi,signal_days,valid_days),
        unnest(signal_days) AS signal,unnest(valid_days) AS eligible FROM ledger;
        CREATE TEMP TABLE daily_audit AS SELECT l.*,s.pub source_pub,s.native_amt,s.panda_amt,s.version_id,s.src_member,s.src_start,
        CASE WHEN l.amt IS NULL THEN 'missing_baseline' WHEN l.template<>'general_only' THEN 'template_requires_individual_review'
        WHEN s.pub IS NULL THEN 'no_comparable_dual_edition'
        WHEN EXISTS(SELECT 1 FROM editions p WHERE (p.sid,p.part,p.term)=(s.sid,s.part,s.term)
          AND p.pub>s.pub AND p.pub<l.signal AND (NOT p.clean OR p.amt IS DISTINCT FROM s.panda_amt))
          OR EXISTS(SELECT 1 FROM structured_decisions d WHERE (d.sid,d.part,d.term)=(s.sid,s.part,s.term)
          AND d.pub>s.pub AND d.pub<l.signal AND d.amt IS DISTINCT FROM s.panda_amt)
          THEN 'later_version_not_comparable'
        WHEN s.native_amt<>s.panda_amt THEN 'same_edition_source_disagreement'
        WHEN l.amt=s.panda_amt THEN 'baseline_matches_dated_dual_source_edition'
        ELSE 'baseline_differs_from_prior_dual_source_edition' END comparison
        FROM daily l ASOF LEFT JOIN same_clock s ON l.sid=s.sid AND l.part=s.part AND l.term=s.term AND l.signal>s.pub;
        CREATE TEMP TABLE audit_segments AS SELECT * EXCLUDE(signal,eligible),count(*)::BIGINT AS days,
        count_if(eligible)::BIGINT AS eligible_days,min(signal) lo,max(signal) hi FROM daily_audit GROUP BY ALL""")


def _balanced_total(doc,end,eligible):
    """Read the paired closing columns in the signed balance continuation and the key-figures table."""
    from .ml_complete_field_repairs import AMOUNT
    amounts=eligible.get(('assets',str(end)),set())
    if not amounts:return []
    summaries=set();balances=set()
    for n,pg in enumerate(doc,1):
        text=pg.get_text()
        if not any(x in compact(text) for x in ('总资产','负债和所有者权益总计')):continue
        lines=[s.strip() for s in pg.get_text(sort=True).splitlines() if s.strip()]
        def columns(line,label):
            match=re.fullmatch(label+r'\s+(.+)',line)
            if not match:return ()
            vals=match[1].split()
            if len(vals)<2 or not all(AMOUNT.fullmatch(v) for v in vals[:2]):return ()
            return tuple(Decimal(v.replace(',','').replace('(','-').replace(')','')) for v in vals[:2])
        for i,line in enumerate(lines):
            if columns(line,'总资产') and any(re.search('本报告期末.*上年度末',compact(z)) for z in lines[max(0,i-9):i]):
                summaries.add((n,columns(line,'总资产')))
        head=''.join(compact(z) for z in lines[:12])
        if not (any(compact(z) in ('合并资产负债表(续)','合并资产负债表') for z in lines[:5])
                and f'{end.year}年{end.month}月{end.day}日' in head and '人民币元' in head
                and '期末余额上年年末余额' in head and '母公司资产负债表' not in head):
            continue
        data={}
        for label in ('负债合计','所有者权益合计','负债和所有者权益总计'):
            matches={columns(line,label) for line in lines if columns(line,label)}
            if len(matches)==1:data[label],=matches
        if len(data)==3 and all(a+b==s for a,b,s in zip(data['负债合计'],data['所有者权益合计'],data['负债和所有者权益总计'])):
            balances.add((n,data['负债和所有者权益总计']))
    return [('assets',str(end),vals[0],n,n,'元',f'signed_summary@{j}+liabilities_and_equity')
            for n,vals in balances for j,other in summaries if vals==other and vals[0] in amounts]


def _scan_rows(doc,item,eligible,prior_basis):
    """A balance comparison in a periodic report normally names the preceding December close.
    Only its explicitly dated current column can support a missing nonannual balance endpoint.
    """
    from .annual_recovery_profit import CAS,CNY,_identity_page
    from .financial_repair_pages import issuer_proof
    end=quarter_end(item.get('quarter')) if item.get('quarter') else None
    if not end or item['kind'] not in ('report','corrected_report'):
        cells,status,_=extract_report(doc,item,{item['symbol']:[]})
        return [(r['term'],r['part'],Decimal(r['amt']),r['page'],r.get('header_page',r['page']),r['unit'],r['basis'])
                for r in cells if (r['term'],r['part']) in eligible],status
    texts=[p.get_text() for p in doc]
    bodies=[compact(t) for t in texts]
    identity=issuer_proof(doc,item,True) or _identity_page(doc,bodies,item['symbol'])
    if not identity:
        return [],'issuer_not_verified'
    from .financial_disclosure import read_statements
    diag={}
    read_statements(doc,item,core_fields=('revenue','parent_equity','total_assets'),diagnostics=diag)
    cas=next((n for n,b in enumerate(bodies,1) if CAS.search(b)),None)
    cny=next((n for n,b in enumerate(bodies,1) if CNY.search(b)),None)
    signed_quarter=end.month in (3,9) and re.search(
        fr"{end.year}年第{'一' if end.month==3 else '三'}季度报告",''.join(bodies[:2])) and any(
            '财务报表' in b and ('财务报告' in b or '资产负债表' in b) for b in bodies)
    if diag['alternative_basis'] or not ((cas or diag['explicit_cas']) and (cny or diag['explicit_cny'])
            or prior_basis and (signed_quarter or diag['domestic_quarter_template'])):
        return [],'accounting_basis_currency_unverified'
    basis=f'{item["sha256"]}@CAS{cas}@CNY{cny}' if cas and cny else prior_basis or 'explicit_currency_and_cas'
    found=[(*v[:-1],str(basis)+'|'+v[-1]) for v in _balanced_total(doc,end,eligible)]; layouts={}
    for i,raw in enumerate(texts):
        matches={x[2] for line in raw.splitlines() if (x:=HEADING.fullmatch(compact(line))) and x[1]=='合并'}
        if not matches.intersection(TABLE.values()):
            continue
        hd=i+1
        for tab in matches.intersection(TABLE.values()):
            slines=[compact(z) for z in doc[i].get_text(sort=True).splitlines() if z.strip()]
            starts=[j for j,z in enumerate(slines) if (m:=HEADING.fullmatch(z)) and m[1]=='合并' and m[2]==tab]
            if not starts:continue
            start=starts[0]
            local=slines[max(0,start-2):start+12]
            units=set(UNIT.findall(''.join(local)))
            if len(units)!=1:continue
            unit,=units
            for (term,part),amts in eligible.items():
                side='current' if part==str(end) else 'comparative'
                if TABLE[term]!=tab or side=='comparative' and (term!='revenue' or part!=str(end.replace(year=end.year-1))):
                    continue
                for pg in range(hd,min(len(doc),hd+4)+1):
                    marker={'revenue':'营业收入','parent_equity':'归属于母公司','assets':'资产总计'}[term]
                    if marker not in bodies[pg-1]:continue
                    for k in range(max(1,pg-4),pg+1):
                        if k not in layouts:layouts[k]=_layout(doc[k-1])
                    local_layout={k:layouts[k] for k in range(max(1,pg-4),pg+1)}
                    for amt in amts:
                        cell=dict(term=term,amt=str(amt),page=pg,unit=unit,side=side,part=part)
                        reason,physical=_check_cell(cell,end,local_layout)
                        if reason is None and physical==amt:
                            found.append((term,part,amt,pg,hd,unit,str(basis)))
    return found,'located' if found else 'exact_consolidated_period_column_unverified'

def _documents(c,reader,pins,filing):
    from .ml_coverage_filings import earlier_basis
    import fitz
    stores=_receipt_stores(reader,pins,filing)
    dirs=reader.json(reader.json(pins['directory'])['outputs']['directory'])['documents']
    needs=defaultdict(list)
    for sid,main,part,term,hi in c.execute('SELECT DISTINCT sid,report_period,part,term,hi FROM need').fetchall():
        needs[sid].append((main,part,term,hi))
    sources=defaultdict(set)
    for sid,part,term,amt in c.execute('SELECT DISTINCT sid,part,term,amt FROM editions WHERE amt IS NOT NULL').fetchall():
        sources[sid,part,term].add(amt)
    parents=defaultdict(list)
    for sid,day,w in earlier_basis(reader):
        if sid in needs:parents[sid].append((str(day),w))
    traces={}
    for did,sid,day,sha,url in c.execute('SELECT DISTINCT id,sid,pub,sha,url FROM traces WHERE sid IN (SELECT sid FROM need)').fetchall():
        if not sha: continue
        traces[did]=(sha,url)
        for store in stores:
            receipt=store/'receipts'/did[:2]/(did+'.json')
            if not receipt.exists():continue
            record=read(receipt)
            if (record.get('explicit_basis') and (record.get('document') or {}).get('sha256')==sha and record.get('url')==url):
                reader.file(record['document'])
                parents[sid].append((str(day),sha))
                break
    # Quarter reports use the issuer's latest already-public CAS/CNY annual or interim report.
    # Inspect the actual signed carrier and bind both basis pages and the immutable PDF.
    from .annual_recovery_profit import CAS,CNY,_identity_page
    from .financial_repair_pages import issuer_proof
    candidate_basis=defaultdict(list)
    for item in dirs:
        sid=item.get('symbol')
        if sid in needs and item.get('kind')=='report' and item.get('quarter','') and item['quarter'][-1] in '24' and (
                not REPORT.search(item.get('title','')) and date_evidence(item)):
            candidate_basis[sid].append(item)
    for sid,rows in needs.items():
        clock_days={str(day) for (day,) in c.execute("""SELECT DISTINCT e.pub FROM editions e JOIN need n
            ON (n.sid,n.part,n.term)=(e.sid,e.part,e.term) AND e.pub<n.hi WHERE n.sid=?""",[sid]).fetchall()}
        checked=set()
        for day in sorted(clock_days):
            candidates=sorted((i for i in candidate_basis[sid] if i['announced_on']<=day),
                              key=lambda i:i['announced_on'],reverse=True)
            for item in candidates:
                did=fingerprint([sid,item['announced_on'],item['url']])
                if did in checked:
                    if any(pub==item['announced_on'] for pub,w in parents[sid]):break
                    continue
                checked.add(did)
                side=reader.settings.raw/'official_filings'/'ml_complete_v9'/'pdf_by_url'/did[:2]/(did+'.json')
                if not side.is_file():continue
                rec=read(side)
                if not rec.get('document') or rec['url']!=item['url']:continue
                path=reader.file(rec['document'])
                with fitz.open(path) as doc:
                    bodies=[compact(pg.get_text()) for pg in doc]
                    cp=next((p for p,b in enumerate(bodies,1) if CAS.search(b)),None)
                    rm=next((p for p,b in enumerate(bodies,1) if CNY.search(b)),None)
                    if not cp or not rm or not (issuer_proof(doc,item,True) or _identity_page(doc,bodies,sid)):continue
                    if any(re.search('本(?:公司|集团|合并)?财务报表(?:乃|系|是)?(?:按照|根据)(?:香港|国际)财务报告准则',b) for b in bodies):
                        continue
                    parents[sid].append((item['announced_on'],f'{rec["document"]["sha256"]}@CAS{cp}@CNY{rm}'))
                    break
    reviews=[];seen=set()
    for item in dirs:
        sid=item.get('symbol')
        if sid not in needs or not item.get('url') or not date_evidence(item):continue
        day=date.fromisoformat(item['announced_on'])
        carrier=quarter_end(item['quarter']) if item.get('quarter') else None
        offer=item.get('offering') in ('formal_issuance','financial_review_attachment','published_prospectus_intent')
        regular=item['kind'] in ('report','corrected_report') and carrier is not None and not REPORT.search(item.get('title',''))
        if not regular and not offer:continue
        requested=[(main,part,term) for main,part,term,hi in needs[sid] if part<=day<hi and
                   (offer and day<=main or regular and carrier in (main,part))]
        if not requested:continue
        did=fingerprint([sid,str(day),item['url']])
        if did in seen:continue
        seen.add(did)
        traced=traces.get(did)
        path=None; digest=None; received=None
        if traced:
            digest,url=traced
            if url!=item['url']:raise ValueError('Mismatched traced URL')
            path,received=_receipt(reader,stores,did,digest,url)
        else:
            side=reader.settings.raw/'official_filings'/'ml_complete_v9'/'pdf_by_url'/did[:2]/(did+'.json')
            if side.is_file():
                rec=read(side)
                if rec['url']!=item['url']:raise ValueError('Mismatched cached PDF URL')
                if rec.get('document'):
                    digest=rec['document']['sha256'];path=reader.file(rec['document']);received=rec.get('received')
        cells=[];status='no_verified_cached_original'
        if path:
            prior=max((v for v in parents[sid] if v[0]<=str(day)),default=None)
            expected={(term,str(part)):sources[sid,part,term] for _,part,term in requested}
            with fitz.open(path) as doc:
                cells,status=_scan_rows(doc,dict(item,sha256=digest),expected,prior[1] if prior else None)
        for main,part,term in requested:
            matched=[v for v in cells if (v[0],v[1])==(term,str(part))]
            if not matched:
                reviews.append((sid,main,part,term,carrier,day,did,item['url'],digest,received,item['kind'],None,None,None,None,None,
                                'target_cell_not_located' if cells else status))
            for _,_,amt,page,header,unit,basis in sorted(set(matched)):
                reviews.append((sid,main,part,term,carrier or part,day,did,item['url'],digest,received,item['kind'],amt,page,header,unit,basis,'located'))
    public_rows(c,reviews,'doc_checks',dict(sid='VARCHAR',report_period='DATE',part='DATE',term='VARCHAR',carrier='DATE',
        pub='DATE',doc_id='VARCHAR',url='VARCHAR',sha='VARCHAR',received='VARCHAR',kind='VARCHAR',amt='DECIMAL(32,2)',page='INT',header='INT',
        unit='VARCHAR',basis='VARCHAR',status='VARCHAR'))


def nominate(c):
    c.execute(f"""CREATE TEMP TABLE document_candidates AS SELECT DISTINCT a.sid,a.report_period,k.role,a.part,a.term,a.pub,
        a.amt,a.carrier,k.template,NULL::VARCHAR entity,'{DIRECT}' route,
        concat_ws('|',a.sha||'@'||a.page::VARCHAR,a.unit,'consolidated',CASE WHEN a.term='revenue' THEN 'ytd' ELSE 'instant' END,
        a.url,'header='||a.header::VARCHAR,'basis='||a.basis,'package='||e.version_id) witness,
        greatest(a.received,e.received) received,k.hi cutoff
        FROM doc_checks a JOIN need k USING(sid,report_period,part,term)
        JOIN editions e ON (e.sid,e.part,e.term,e.pub,e.amt)=(a.sid,a.part,a.term,a.pub,a.amt)
            AND e.clean AND e.adj=CASE WHEN a.carrier=a.part THEN 0 ELSE 1 END
        WHERE a.status='located' AND a.pub>=a.carrier AND a.pub<k.hi AND a.received IS NOT NULL
        AND k.template='general_only'""")
    # A later dated comparative snapshot cannot extend an old field without an independent
    # exact original, the native amount, and the corresponding carrier's own dated native package.
    c.execute(f"""CREATE TEMP TABLE nominations AS SELECT * FROM document_candidates
        UNION ALL SELECT DISTINCT o.sid,o.report_period,o.role,o.part,o.term,a.pub,a.amt,a.carrier,o.template,o.entity,
            '{REISSUED}',concat_ws('|',a.sha||'@'||a.page::VARCHAR,a.unit,'consolidated',
             CASE WHEN a.term='revenue' THEN 'ytd' ELSE 'instant' END,a.url,'header='||a.header::VARCHAR,
             'basis='||a.basis,'before='||o.witness),greatest(a.received,o.received),o.cutoff
        FROM document_candidates o JOIN doc_checks a ON (o.sid,o.report_period,o.part,o.term,o.carrier,o.amt)=
             (a.sid,a.report_period,a.part,a.term,a.carrier,a.amt)
        JOIN doc_checks original ON (original.sid,original.report_period,original.part,original.term,original.pub,original.amt)=
             (o.sid,o.report_period,o.part,o.term,o.pub,o.amt) AND original.carrier=o.carrier AND original.kind='report'
             AND contains(o.witness,original.sha)
        WHERE a.kind='corrected_report' AND a.status='located' AND a.received IS NOT NULL AND a.pub>o.pub AND a.pub<o.cutoff
          AND a.sha<>original.sha AND NOT EXISTS(SELECT 1 FROM editions ed
             WHERE (ed.sid,ed.part,ed.term)=(o.sid,o.part,o.term) AND ed.pub BETWEEN o.pub AND a.pub AND
             (NOT ed.clean OR ed.amt IS DISTINCT FROM o.amt))
        UNION ALL SELECT DISTINCT k.sid,k.report_period,k.role,k.part,k.term,p.pub,p.amt,k.report_period,k.template,NULL,
        '{LATER}',concat_ws('|',s.witness,'original_pub='||s.pub::VARCHAR,'prior_package='||p.version_id,
        'carrier_package='||v.version_id,'native='||n.src_member||'@'||n.src_start::VARCHAR,
        'carrier_native='||n2.src_member||'@'||n2.src_start::VARCHAR),greatest(p.received,v.received,s.received),k.hi
        FROM need k JOIN v9_proof s ON (s.sid,s.part,s.term,s.template)=(k.sid,k.part,k.term,k.template)
          AND starts_with(s.route,'printed_') AND s.carrier=s.part
        JOIN main_clocks m ON m.symbol=left(k.sid,6) AND m.period=k.report_period
        JOIN editions p ON (p.sid,p.part,p.term,p.pub,p.amt)=(k.sid,k.part,k.term,m.pub,s.amt) AND p.clean AND p.adj=1
        JOIN editions v ON (v.sid,v.part,v.term,v.pub)=(k.sid,k.report_period,k.term,p.pub) AND v.clean AND v.adj=0
        JOIN native n ON (n.sid,n.part,n.term,n.amt)=(left(k.sid,6),k.part,k.term,p.amt)
        JOIN native n2 ON (n2.sid,n2.part,n2.term,n2.amt)=(n.sid,k.report_period,k.term,v.amt)
        WHERE k.template='general_only' AND k.part<k.report_period AND s.pub<p.pub AND p.pub<k.hi
        AND NOT EXISTS(SELECT 1 FROM structured_decisions d WHERE (d.sid,d.part,d.term)=(k.sid,k.part,k.term)
            AND d.pub BETWEEN s.pub AND p.pub AND (d.amt<>s.amt OR d.decision IN
            ('same_day_disagreement','known_issuer_conflict','accounting_basis_guard','comparative_scope_change','undated_revision')))
        AND NOT EXISTS(SELECT 1 FROM editions x WHERE (x.sid,x.part,x.term)=(k.sid,k.part,k.term) AND
            (x.pub IS NULL OR x.pub BETWEEN s.pub AND p.pub AND (NOT x.clean OR x.amt IS DISTINCT FROM p.amt)))
        AND NOT EXISTS(SELECT 1 FROM structured_events e WHERE e.security_id=k.sid AND
           (e.stated_period=k.part OR e.stated_period IS NULL AND try_cast(e.CorrectionYear AS INT)=year(k.part))
           AND (e.event_day IS NULL OR e.event_day BETWEEN s.pub AND p.pub) AND
           (nullif(e.AccountingSubjectCode,'') IS NULL OR e.AccountingSubjectCode=
           CASE k.term WHEN 'assets' THEN 'A001000000' WHEN 'parent_equity' THEN 'A003100000' ELSE 'B001101000' END));
        CREATE TEMP TABLE structured_candidates AS SELECT sid,part,term,pub,amt,carrier,template,entity,route,witness,
        received,max(cutoff) cutoff FROM nominations GROUP BY ALL""")

def publish_companions(settings,queue_ref):
    """Reconcile all six roles, run the dated-document adjudication and freeze cash evidence."""
    from .annual_recovery_cash import cash_proof
    reader=PublicationReader(settings)
    pins=read(RELEASE);queue=reader.json(queue_ref)
    if queue['dependencies']['v9']!=pins['panel']:
        raise ValueError('Companion scope does not belong to the registered panel')
    deps=dict(queue=queue_ref,panel=pins['panel'],evidence=pins['evidence'],filings=pins['filings'],directory=pins['directory'],
              history=read(V4)['history'],implementation={n:sha256(Path(__file__).with_name(n+'.py')) for n in (
              'annual_recovery_companions','annual_recovery_cash','annual_recovery_profit','ml_complete_field_repairs',
              'ml_complete_evidence','profit_pilot_structured','financial_disclosure','ml_complete_filings','ml_coverage_filings')})
    folder=settings.reports/NAME/'companions'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':2,'memory_limit':'680MB','temp_directory':str(out/'scratch')}) as c:
            _scope(c,reader,queue,pins);filing=_sources(c,reader,pins);_reconcile(c)
            print('Companion ledger',c.execute('SELECT count(*),count(DISTINCT(sid,report_period)) FROM ledger').fetchone(),flush=True)
            _documents(c,reader,pins,filing)
            print('Companion document checks',c.execute('SELECT status,count(*) FROM doc_checks GROUP BY 1').fetchall(),flush=True)
            nominate(c)
            _version_gates(c,reader,pins)
            c.execute("""CREATE TEMP TABLE companion_intervals AS SELECT DISTINCT n.sid,n.report_period,n.role,n.part,n.term,
                n.template,n.carrier,n.entity,n.pub,least(p.last_day,n.cutoff) last_day,n.amt,n.route,n.witness,n.received
                FROM nominations n JOIN decisions d USING(sid,part,term,template,carrier,pub,route,witness,amt)
                JOIN proofs p USING(sid,part,term,template,pub,amt) WHERE d.decision='accepted'
                AND p.carrier=n.carrier AND p.route=n.route AND p.witness=n.witness""")
            cash_proof(c,reader,queue_ref)
            c.execute('CREATE TEMP TABLE approved AS SELECT '+COLUMNS+' FROM companion_intervals UNION ALL SELECT '+COLUMNS+' FROM annual_cash_evidence')
            c.execute("""CREATE TEMP TABLE field_review AS WITH detail AS (SELECT k.*,
                (SELECT count(DISTINCT doc_id) FROM doc_checks x WHERE (x.sid,x.report_period,x.part,x.term)=(k.sid,k.report_period,k.part,k.term)) checked_files,
                (SELECT string_agg(DISTINCT status,'|' ORDER BY status) FROM doc_checks x WHERE
                (x.sid,x.report_period,x.part,x.term)=(k.sid,k.report_period,k.part,k.term)) document_outcomes,
                (SELECT count(*) FROM doc_checks x WHERE (x.sid,x.report_period,x.part,x.term)=(k.sid,k.report_period,k.part,k.term) AND x.status='located') printed_cells,
                (SELECT string_agg(DISTINCT d.decision,'|' ORDER BY d.decision) FROM nominations n JOIN decisions d
                 USING(sid,part,term,template,carrier,pub,route,witness,amt) WHERE (n.sid,n.report_period,n.role)=(k.sid,k.report_period,k.role)) decision_outcomes,
                (SELECT count(*) FROM approved a WHERE (a.sid,a.report_period,a.role)=(k.sid,k.report_period,k.role)
                 AND a.pub<k.hi AND a.last_day>=k.lo) signal_intervals,
                (SELECT count(*) FROM native n WHERE (n.sid,n.part,n.term)=(left(k.sid,6),k.part,k.term) AND n.amt IS NOT NULL) native_fields,
                (SELECT count(*) FROM editions e WHERE (e.sid,e.part,e.term)=(k.sid,k.part,k.term) AND e.clean AND e.amt IS NOT NULL AND e.pub<k.hi) dated_panda_editions
                FROM need k)
                SELECT *,CASE WHEN signal_intervals>0 THEN 'approved_target_window'
                    WHEN decision_outcomes='accepted' THEN 'accepted_edition_expires_before_target'
                    WHEN decision_outcomes IS NOT NULL THEN decision_outcomes
                    WHEN printed_cells>0 THEN 'printed_cell_without_matching_clean_dated_package'
                    WHEN dated_panda_editions=0 THEN 'no_clean_dated_panda_amount_or_verified_target_cell'
                    WHEN checked_files=0 THEN 'no_cached_report_for_required_period'
                    ELSE 'required_period_named_consolidated_cell_not_verified' END outcome FROM detail;
                CREATE TEMP TABLE year_review AS SELECT s.sid,s.fy,s.report_period,x.role,x.term,
                count(DISTINCT l.month) financial_months,coalesce(sum(l.days) FILTER(WHERE l.amt IS NOT NULL),0)::BIGINT present_days,
                coalesce(sum(l.days) FILTER(WHERE l.amt IS NULL),0)::BIGINT missing_days,
                coalesce(sum(l.eligible_days) FILTER(WHERE l.amt IS NOT NULL),0)::BIGINT present_eligible_days,
                coalesce(sum(l.eligible_days) FILTER(WHERE l.amt IS NULL),0)::BIGINT missing_eligible_days,
                coalesce(sum(l.days) FILTER(WHERE l.comparison='baseline_matches_dated_dual_source_edition'),0)::BIGINT dated_equal,
                coalesce(sum(l.days) FILTER(WHERE l.comparison='same_edition_source_disagreement'),0)::BIGINT same_edition_source_disagreement,
                coalesce(sum(l.days) FILTER(WHERE l.comparison='baseline_differs_from_prior_dual_source_edition'),0)::BIGINT baseline_differs_from_prior_edition
                FROM scope s CROSS JOIN (SELECT DISTINCT role,term FROM ledger) x LEFT JOIN audit_segments l
                ON (l.sid,l.fy,l.report_period,l.role,l.term)=(s.sid,s.fy,s.report_period,x.role,x.term) GROUP BY ALL""")
            if c.execute('SELECT count(*),count(DISTINCT(sid,fy)),count(DISTINCT(sid,report_period)) FROM year_review').fetchone()!=(2916,196,486):
                raise ValueError('Incomplete companion role review')
            names={'approved':'approved','cash_audit':'annual_cash_audit','role_review':'year_review','field_review':'field_review',
                   'edition_ledger':'audit_segments','originals':'doc_checks','nominations':'nominations'}
            paths={name:out/(name+'.parquet') for name in names}
            stats={}
            for name,table in names.items():
                save(c,'FROM '+table+' ORDER BY ALL',paths[name])
                stats[name]=c.execute('SELECT count(*) FROM '+table).fetchone()[0]
            stats.update(issuer_years=196,report_periods=486,issuers=170)
            return paths,stats
    with exclusive_file_lock(settings.state/(NAME+'-companions.lock')):
        checkpoint(settings,reader,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')


if __name__=='__main__':
    import argparse
    from .config import load_settings
    parser=argparse.ArgumentParser()
    parser.add_argument('path');parser.add_argument('sha256')
    args=parser.parse_args()
    print(publish_companions(load_settings(),vars(args)),flush=True)
