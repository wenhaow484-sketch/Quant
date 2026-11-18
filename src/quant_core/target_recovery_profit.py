"""Recover the dated YTD / previous FY / prior YTD income components on the frozen target days."""
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path
import inspect
import re

import duckdb

from .annual_recovery_profit import _identity_page, UNIT, _annual_layout
from .annual_recovery_queue import RELEASE as ANNUAL
from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .financial_disclosure import compact, HEADING
from .financial_filing_campaign import date_evidence
from .financial_repair_pages import issuer_proof
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_equity_bridge import _receipt_stores
from .ml_complete_field_repairs import _date_role, _layout, _number, _row_labels, _wrapped_cents
from .ml_complete_filings import quarter_end
from .ml_complete_profit_identity import check_definitions
from .ml_complete_queue import bind_ref, read, RELEASE as V9
from .ml_disclosure_evidence import public_rows
from .ml_disclosure_queue import V4, V6
from .profit_pilot import RELEASE as PILOT
from .profit_pilot_filings import _receipt
from .profit_pilot_queue import historical_components
from .profit_pilot_structured import _version_gates
from .published_experiments import PublicationReader
from .style_coverage_sources import bind
from .style_panel import save
from .target_recovery_queue import NAME


TERMS={'parent_profit':'parent_profit','profit':'net_profit','revenue':'revenue'}
SOURCE_COLUMNS=dict(sid='VARCHAR',carrier='DATE',part='DATE',pub='DATE',doc_id='VARCHAR',url='VARCHAR',
    sha='VARCHAR',received='VARCHAR',term='VARCHAR',side='VARCHAR',amount='DECIMAL(32,2)',pdf_page='INT',
    header_page='INT',identity_page='INT',unit='VARCHAR',status='VARCHAR',version_id='VARCHAR',issuer_proof='VARCHAR')
REPORT_NAMES={3:'第一季度',6:'半年度',9:'第三季度',12:'年度'}
ROUTE='printed_target_income_statement'


def _columns(layout,heading,end):
    """Require exactly two physically separate amount columns for the cumulative reporting period."""
    hy,title=heading
    items=[(x,y,r,t) for x,y,r,t in layout if hy<y<=hy+150]
    # Some Q3 forms print four columns: Q3, prior Q3, nine months, prior nine months.
    # Every physical column must have an independently readable year and period.
    positions=[]
    for x,y,r,t in items:
        if end.month!=9 or not re.match(r'^20\d\d年(?:第三|前三)季',t):
            continue
        below=[(yy,txt) for xx,yy,rr,txt in items if 0<yy-y<=19 and abs((x+r)-(xx+rr))<24
               and re.fullmatch(r'(?:度)?\([17][-—至]9月\)',txt)]
        label=t if not below else t+min(below)[1]
        hit=re.fullmatch(r'(20\d{2})年(第三|前三)季度(?:\(([17])[-—至]9月\))?',label)
        if hit and int(hit[1]) in (end.year,end.year-1) and (not hit[3] or hit[3]==('1' if hit[2]=='前三' else '7')):
            positions.append((x,y,r,('current' if int(hit[1])==end.year else 'comparative')
                              if hit[2]=='前三' else 'q'+hit[1]))
    positions.sort()
    if len(positions)==4 and max(v[1] for v in positions)-min(v[1] for v in positions)<13:
        roles={v[3] for v in positions}
        if roles=={'current','comparative','q'+str(end.year),'q'+str(end.year-1)} and all(
                left[2]<right[0] for left,right in zip(positions,positions[1:])):
            top=max(v[1] for v in positions)
            if {u for _,y,_,t in items if y<=top+3 for u in UNIT.findall(t)}=={'元'}:
                return top,tuple(((x+r)/2,role) for x,_,r,role in positions)
    candidates=[]
    for x,y,r,t in items:
        core=re.sub(r'\((?:1[-—至]0?\d{1,2}月|经审计|未经审计)\)$','',t)
        role=_date_role(core,'income',end)
        if role in ('current','comparative'):
            candidates.append((x,y,r,role,core))
    for left in sorted(candidates,key=lambda z:z[1]):
        for right in candidates:
            if left[2]>=right[0] or abs(left[1]-right[1])>12 or {left[3],right[3]}!={'current','comparative'}:
                continue
            top=max(left[1],right[1])
            start=[t for _,y,_,t in items if y<=top+3]
            unit={u for t in start for u in UNIT.findall(t)}
            year_end=any(re.fullmatch(fr'{end.year}年(?:0?1月0?1日)?(?:0?1[-—–至到~]0?{end.month}月(?:\d{{1,2}}日)?|'+
                                     {3:'第一季度',6:'半年度',9:'前三季度',12:'度'}[end.month]+')',t) for t in start)
            dated=all(_date_role(v[4],'income',end) and str(end.year-i) in v[4]
                      for i,v in ((0,left if left[3]=='current' else right),(1,right if right[3]=='comparative' else left)))
            ytd=dated or year_end or '年初到报告期末' in title or '年初至报告期末' in title or end.month in (3,6,12)
            if not ytd or unit!={'元'} or any(re.search(r'调整前|调整后|追溯|重述|外币|港元|美元|单季|本季度发生额',t) for t in start):
                continue
            if any(x>=left[0]-3 and abs(y-top)<=4 and t not in (left[4],right[4]) and
                   not (x==left[0] or x==right[0]) for x,y,_,t in items):
                continue
            return top,tuple(((v[0]+v[2])/2,v[3]) for v in (left,right))
    return None


def _whole_caption(layout):
    """Preserve a subject whose qualifying loss text occupies up to three native lines."""
    output=list(layout)
    for i,(x,y,r,t) in enumerate(layout):
        label=re.sub(r'^(?:[一二三四五六七八九十]+[、.]|[12][、.]|其中:)+','',t)
        if not (label.startswith('归属') or label.startswith('净利润')):
            continue
        # Only concatenate left-column fragments. Stop before a new numbered statement row.
        neighbors=sorted((cy,rr,token) for xx,cy,rr,token in layout if 0<cy-y<=42 and x-45<=xx<r
                         and _number(token,1) is None)
        current=label
        for cy,rr,token in neighbors:
            if not re.match(r'^(?:的|净利润|利润|\(|[“”"－\-]|号|填列|列\))',token):
                break
            current+=token
            if re.match(r'^归属于母公司(?:股东|所有者)的净利润(?:\(|$)',current):
                output.extend((x,yy,max(r,rr),'归属于母公司股东的净利润') for yy in ((y+cy)/2,cy))
            elif current.startswith('净利润('):
                output.append((x,(y+cy)/2,max(r,rr),'净利润'))
            if current.endswith(')'):
                break
    return output


def _table_pairs(layouts,end):
    found=defaultdict(set)
    header=None
    spill=None
    for page,layout in sorted(layouts.items()):
        # Headings from every statement are barriers, incl. a subsequent parent-only statement on the same page.
        layout=_whole_caption(_annual_layout(layout,end))
        if spill:
            prev,pre,title=spill
            if page==prev+1:
                start=[z for z in layout if z[1]<195]
                merged=pre+[(x,yy+25,r,t) for x,yy,r,t in start]
                col=_columns(merged,(0,title),end)
                if col:header=(prev,col[0]-25,col[1])
            spill=None
        heads=sorted((y,t) for _,y,_,t in layout if HEADING.fullmatch(t) or
            re.fullmatch(r'(?:[一二三四五六七八九十\d、.()]+)?(?:合并及母公司|母公司|公司)?(?:财务报表附注|单季(?:度)?利润表)',t))
        marks=[(float('-inf'),None),*heads,(float('inf'),None)]
        for (hy,title),(end_y,_) in zip(marks,marks[1:]):
            if title:
                header=None
                h=HEADING.fullmatch(title)
                if h and h[1]=='合并' and h[2]=='利润表':
                    col=_columns([z for z in layout if z[1]<end_y],(hy,title),end)
                    if col:header=(page,*col)
                    elif end_y==float('inf') and not any(y>hy and _number(t,1) is not None and '.' in t for _,y,_,t in layout):
                        # Only the title, period and unit preceded the page break. Rebase
                        # the following page header, with its year cells still in original x.
                        lead=[(x,5,r,t) for x,y,r,t in layout if y>hy]
                        spill=(page,lead,title)
            if not header or page-header[0]>4:
                continue
            hp,top,cols=header
            low=max(hy,top) if hp==page else hy
            places=[v for v in layout if low<v[1]<end_y]
            nums=[(x,y,r,value) for x,y,r,t in places if (value:=_number(t,1)) is not None]
            for term,field in TERMS.items():
                for label_right,ly in _row_labels(places,field,term):
                    near=[z for z in nums if z[0]>label_right and abs(z[1]-ly)<=9]
                    for _,ay,_,_ in near:
                        row=sorted({z for z in near if abs(z[1]-ay)<2.6})
                        if len(row)!=len(cols) or any(_wrapped_cents(places,x,y,r) for x,y,r,_ in row):
                            continue
                        gap=cols[1][0]-cols[0][0]
                        if any(abs((x+r)/2-center)>=gap*.49 for (x,_,r,_),(center,_) in zip(row,cols)):
                            continue
                        found[term].add((tuple((role,z[3]) for z,(_,role) in zip(row,cols)
                                              if role in ('current','comparative')),page,hp))
    return found


def _scan(job):
    import fitz
    sid,end,pub,did,url,path,sha,received,expect=job
    def rows(status,identity=None,found=None,issuer=None):
        out=[]
        for term in TERMS:
            pairs=(found or {}).get(term,())
            values={tuple(sorted(roles)) for roles,_,_ in pairs}
            for side in ('current','comparative'):
                part=end if side=='current' else end.replace(year=end.year-1)
                candidate=expect.get((term,side))
                amount=page=hp=None
                state=status
                if found is not None and len(values)==1:
                    amount=dict(next(iter(values)))[side]
                    _,page,hp=min(pairs,key=lambda z:(z[1],z[2]))
                    state='printed_exact_version' if candidate and amount==candidate[0] else 'printed_without_matching_version'
                out.append((sid,end,part,pub,did,url,sha,received,term,side,str(amount) if amount is not None else None,page,hp,identity,
                    '元' if amount is not None else None,state,candidate[1] if candidate and candidate[0]==amount else None,issuer))
        return out
    with fitz.open(path) as doc:
        fitz.TOOLS.mupdf_display_errors(False)
        fitz.TOOLS.mupdf_display_warnings(False)
        fitz.TOOLS.mupdf_warnings()
        texts=[compact(p.get_text()) for p in doc]
        identity=_identity_page(doc,texts,sid)
        issuer='labelled_issuer_code' if identity else issuer_proof(doc,dict(symbol=sid,url=url,announced_on=str(pub)),True)
        if issuer and not identity:
            identity=next((n for n,t in enumerate(texts,1) if (sid[:6] in t if issuer=='labelled_security_code'
                           else '编制单位:'+issuer.split(':')[-1] in compact(doc[n-1].get_text(sort=True)))),None)
        if not identity or not any(f'{end.year}年{REPORT_NAMES[end.month]}报告' in txt for txt in texts[:4]):
            return rows('issuer_or_cover_period_unverified',identity)
        head_pages=[p for p,txt in enumerate(texts,1) if '合并利润表' in txt or
                    re.search('合并年初[至到]报告期末利润表',txt)]
        pages={q for p in head_pages for q in range(p,min(p+4,len(doc))+1)}
        found=_table_pairs({p:_layout(doc[p-1]) for p in sorted(pages)},end)
        if re.search('cannot find object in xref|cannot find startxref|broken document',fitz.TOOLS.mupdf_warnings(),re.I):
            return rows('unreadable_original',identity)
        return rows('cumulative_columns_or_subject_unresolved',identity,found,issuer)


def _sources(c,r,q,v):
    bind_ref(c,r,'queue_days',q['outputs']['days'])
    c.execute("""CREATE TEMP TABLE days AS FROM queue_days WHERE cohort='profit_revenue';
        CREATE TEMP TABLE scope AS SELECT security_id sid,report_period carrier,min(first_disclosure) first_pub,
            min(trade_date::DATE) lo,max(trade_date::DATE) hi FROM days GROUP BY 1,2;
        CREATE TEMP TABLE study_parts AS SELECT DISTINCT sid,unnest([carrier,last_day(carrier-INTERVAL '1 year'),
            make_date(year(carrier)-1,12,31)]) part FROM scope""")
    if c.execute("""SELECT count(*),count_if(price_volume_valid),count(DISTINCT(security_id,report_period)),
        count_if(security_id<>stock_code OR kind<>'general_only' OR parent_profit_ttm_cny IS NOT NULL
        OR consolidated_profit_ttm_cny IS NOT NULL) FROM days""").fetchone()!=(171440,164809,1943,0):
        raise ValueError('Target profit cohort or amount status changed')
    e=r.json(v['evidence']);f=r.json(v['filings']);h=r.json(read(V4)['history'])
    cat=r.json(h['dependencies']['catalog']);w=r.json(cat['dependencies']['wide'])
    check_definitions({i['id']:i for i in r.json(cat['outputs']['fields'])})
    for name,key in [('structured_dates','main_dates'),('structured_decisions','decisions'),('published','proofs')]:
        bind_ref(c,r,name,e['outputs'][key])
    bind_ref(c,r,'structured_events',cat['events']);bind_ref(c,r,'traces',f['outputs']['traces'])
    bind(c,'structured_versions_source',[r.file(x['file']) for x in r.json(e['dependencies']['financial'])['partitions']])
    bind(c,'inc_source',[r.file(x['parquet']) for x in w['parts']['FS_Comins'].values()])
    c.execute("""CREATE TEMP TABLE editions AS SELECT p.security_id sid,p.report_end::DATE part,p.announced_on::DATE pub,
        p.if_adjusted adj,p.net_profit::DECIMAL(32,2) profit,p.parent_profit::DECIMAL(32,2) parent_profit,
        p.revenue::DECIMAL(32,2) revenue,p.version_id,p.retrieved_at::VARCHAR received,
        count(*) OVER(PARTITION BY p.security_id,p.report_end,p.announced_on) copies,
        p.balance_check,(p.security_id=p.stock_code AND p.same_day_contents=1 AND
         p.reported_currency IN ('CNY','unspecified_by_supplier') AND p.reported_unit IN ('元','unspecified_by_supplier')
         AND p.accounting_standard IN ('PRC_CAS','unspecified_by_supplier') AND
         p.statement_package='balance_instant_income_and_cashflow_ytd_candidates') IS TRUE income_identity,
        (income_identity AND p.balance_check='pass') IS TRUE clean
        FROM structured_versions_source p SEMI JOIN study_parts t ON (t.sid,t.part)=(p.security_id,p.report_end::DATE);
        CREATE TEMP TABLE inc AS SELECT Stkcd,Accper::DATE part,B002000000::DECIMAL(32,2) profit,
          B002000101::DECIMAL(32,2) parent_profit,B001101000::DECIMAL(32,2) revenue,src_member,src_start
          FROM inc_source WHERE Typrep='A' AND (Stkcd,Accper::DATE) IN (SELECT left(sid,6),part FROM study_parts)
          QUALIFY count(*) OVER(PARTITION BY Stkcd,Accper)=1""")
    return f


def _originals(c,r,v,f):
    directory=r.json(r.json(v['directory'])['outputs']['directory'])['documents']
    stores=_receipt_stores(r,v,f)
    scopes={(s,k):(first,hi) for s,k,first,hi in c.sql('SELECT sid,carrier,first_pub,hi FROM scope').fetchall()}
    tr={did:(sha,url) for did,sha,url in c.sql('SELECT id,sha,url FROM traces WHERE sha IS NOT NULL').fetchall()}
    exp=defaultdict(dict)
    for sid,part,pub,adj,net,par,rev,vid in c.sql("""SELECT sid,part,pub,adj,profit,parent_profit,revenue,version_id
        FROM editions WHERE income_identity AND copies=1 AND (adj=0 AND clean OR adj=1) AND pub>=part""").fetchall():
        for term,val in [('parent_profit',par),('profit',net),('revenue',rev)]:
            if val is not None:exp[sid,part,pub,adj][term]=(val,vid)
    jobs={}
    for src in directory:
        end=quarter_end(src.get('quarter'));key=src['symbol'],end
        if key not in scopes or src['kind'] not in ('report','corrected_report') or not date_evidence(src) or any(
                x in src['title'] for x in ('英文','摘要','正文')):
            continue
        pub=datetime.fromisoformat(src['announced_on']).date()
        if pub>=scopes[key][1] or pub<end:
            continue
        sid=key[0];url=src['url'];did=fingerprint([sid,str(pub),url])
        if did in jobs or did not in tr or tr[did][1]!=url:
            continue
        digest=tr[did][0];path,rc=_receipt(r,stores,did,digest,url)
        if not rc or not datetime.fromisoformat(rc).tzinfo:
            raise ValueError('Original has no dated acquisition receipt')
        expected={}
        for side,part,adj in [('current',end,0),('comparative',end.replace(year=end.year-1),1)]:
            expected.update({(term,side):value for term,value in exp[sid,part,pub,adj].items()})
        jobs[did]=(sid,end,pub,did,url,str(path),digest,rc,expected)
    print(f'Income statement originals: {len(jobs)}',flush=True)
    results=[]
    with ProcessPoolExecutor(max_workers=4) as workers:
        for i,rows in enumerate(workers.map(_scan,jobs.values(),chunksize=4),1):
            results.extend(rows)
            if i%300==0:print(f'Inspected {i}/{len(jobs)} local originals',flush=True)
    public_rows(c,results,'original_pairs',SOURCE_COLUMNS)


def _candidates(c):
    # The prior-YTD figure belongs to the current report's comparative income column. A
    # same-day adjusted FY package, when present, cannot substitute for either YTD column.
    c.execute(f"""CREATE TEMP TABLE structured_candidates AS SELECT p.sid,p.part,p.term,p.pub,p.amount amt,
        p.carrier,'general_only' AS template,NULL::VARCHAR entity,'{ROUTE}' AS route,
        concat_ws('|',p.sha||'@'||p.pdf_page::VARCHAR,p.unit,'consolidated','ytd',p.side,p.url,
        'header='||p.header_page::VARCHAR,'identity='||p.identity_page::VARCHAR,'version='||p.version_id,
        'current_version='||n.version_id,'current_native='||i.src_member||'@'||i.src_start::VARCHAR) witness,
        p.received,s.hi cutoff
        FROM original_pairs p JOIN scope s USING(sid,carrier)
        JOIN editions n ON (n.sid,n.part,n.pub)=(p.sid,p.carrier,p.pub) AND n.adj=0 AND n.clean AND n.copies=1
        LEFT JOIN inc i ON i.Stkcd=left(p.sid,6) AND i.part=p.carrier
        WHERE p.term IN ('profit','parent_profit') AND p.status='printed_exact_version'
        AND p.pub>=s.first_pub
        AND (CASE p.term WHEN 'profit' THEN n.profit ELSE n.parent_profit END =
          CASE p.term WHEN 'profit' THEN i.profit ELSE i.parent_profit END OR
          EXISTS (SELECT 1 FROM original_pairs a WHERE (a.doc_id,a.term,a.side,a.status)=
            (p.doc_id,p.term,'current','printed_exact_version')))
        """)
    # A formal carrier and its unadjusted Panda current edition date the independent
    # consolidated CSMAR current amounts. This supplies FY/current amounts when the
    # ordinary report was not in the old V9 missing-component queue.
    c.execute("""INSERT INTO structured_candidates WITH periods AS (
        SELECT sid,unnest([carrier,make_date(year(carrier)-1,12,31)]) part,hi FROM scope), k AS (
        SELECT sid,part,max(hi) hi FROM periods GROUP BY 1,2)
        SELECT DISTINCT k.sid,k.part,x.term,p.pub,x.amt,k.part,'general_only',NULL,
        'target_dated_native_income',concat_ws('|',d.member,p.version_id,n.src_member||'@'||n.src_start::VARCHAR),
        p.received,k.hi FROM k JOIN editions p USING(sid,part) JOIN inc n ON (n.Stkcd,n.part)=(left(k.sid,6),k.part)
        JOIN structured_dates d ON (d.symbol,d.period,d.pub)=(n.Stkcd,k.part,p.pub)
        CROSS JOIN LATERAL(VALUES ('profit',p.profit),('parent_profit',p.parent_profit)) x(term,amt)
        WHERE p.copies=1 AND p.adj=0 AND p.clean AND p.profit=n.profit AND p.parent_profit=n.parent_profit
        AND p.revenue=n.revenue AND p.pub<k.hi""")
    # The main_dates IPO record links this exact unadjusted edition to a formal offer,
    # audited balance and CSMAR IPO-source profitability ratios. Reuse that signed clock
    # for FY components outside the former V9 queue.
    c.execute("""INSERT INTO structured_candidates WITH annual AS (SELECT sid,make_date(year(carrier)-1,12,31) part,
        max(hi) hi FROM scope GROUP BY 1,2) SELECT DISTINCT k.sid,k.part,x.term,p.pub,x.amt,k.part,'general_only',
        NULL,'target_verified_offering_fy',concat_ws('|',d.member,p.version_id),p.received,k.hi FROM annual k
        JOIN editions p USING(sid,part) JOIN structured_dates d ON (d.symbol,d.period,d.pub)=(left(k.sid,6),k.part,p.pub)
        CROSS JOIN LATERAL(VALUES ('profit',p.profit),('parent_profit',p.parent_profit)) x(term,amt)
        WHERE p.copies=1 AND p.adj=0 AND p.clean AND p.pub<k.hi
          AND starts_with(d.member,'IPO|') AND split_part(d.member,'|',3)=p.version_id AND x.amt IS NOT NULL""")


def _freeze_days(c,r,v):
    c.execute("""CREATE TEMP TABLE pure_profit_days(security_id VARCHAR,stock_code VARCHAR,
        trade_date TIMESTAMP,report_period DATE,parent_gap BOOLEAN,net_gap BOOLEAN);
        CREATE TEMP TABLE pilot_selection AS SELECT sid security_id,carrier report_period FROM scope""")
    for i,(month,ref) in enumerate(sorted(r.json(v['panel'])['months'].items())):
        outputs=r.json(ref);o=outputs['outputs']
        c.execute('CREATE OR REPLACE TEMP TABLE financial_inputs AS SELECT * FROM days WHERE month_key=?',[month])
        for n in ('amount_delta','repair_amounts'):
            bind_ref(c,r,n,o[n])
        bind_ref(c,r,'context',r.json(outputs['dependencies']['queue'])['outputs']['context'])
        historical_components(c)
        c.execute(('CREATE TEMP TABLE frozen AS ' if i==0 else 'INSERT INTO frozen ')+"""SELECT m.*,
            c.h0_tick,c.parent_block,c.timely OR d.new_clock IS NOT NULL timely,
            c.read_current OR d.new_clock IS NOT NULL OR m.kind='general_only' admit,
            (c.report_period=m.report_period OR d.new_clock IS NOT NULL AND d.first_disclosure=m.first_disclosure)
            main_matches FROM month_components m JOIN context c USING(ord,security_id,stock_code,trade_date)
            LEFT JOIN amount_delta d ON (m.ord,m.security_id,m.stock_code,m.trade_date,m.report_period)=
                (d.ord,d.security_id,d.stock_code,d.trade_date,d.report_period)""")
    if c.sql('SELECT count(*),count(DISTINCT(month_key,ord)) FROM frozen').fetchone()!=(171440,171440):
        raise ValueError('Lost or duplicated target days in component provenance')


def _income_exceptions(c):
    """Review only the comparative income figure. Balance-sheet failure is retained on the observed edition."""
    # When the previous period predates listing, the supplier's adjusted comparative may
    # contain only income flows alongside the current package. The printed paired fields
    # identify these amounts independently. Same-day values or later bounds still apply.
    c.execute(f"""CREATE TEMP TABLE income_exceptions AS WITH nominated AS (
        SELECT d.*,z.balance_check comparative_balance,n.balance_check current_balance,z.version_id comparative_version,
          n.version_id current_version,p.sha,p.pdf_page,p.header_page
        FROM decisions d JOIN original_pairs p ON (d.sid,d.part,d.term,d.pub,d.amt,d.carrier)=
           (p.sid,p.part,p.term,p.pub,p.amount,p.carrier) AND contains(d.witness,p.sha||'@'||p.pdf_page::VARCHAR||'|')
        JOIN original_pairs a ON (p.doc_id,p.term)=(a.doc_id,a.term) AND a.side='current' AND a.status='printed_exact_version'
        JOIN editions z ON (z.sid,z.part,z.pub,z.version_id)=(p.sid,p.part,p.pub,p.version_id)
        JOIN editions n ON (n.sid,n.part,n.pub,n.version_id)=(a.sid,a.part,a.pub,a.version_id)
        JOIN inc i ON (i.Stkcd,i.part)=(left(p.sid,6),p.carrier)
        WHERE d.route='{ROUTE}' AND d.decision='panda_version_conflict'
          AND p.side='comparative' AND p.status='printed_exact_version'
          AND z.adj=1 AND z.balance_check IN ('missing','fail') AND z.income_identity AND z.copies=1
          AND n.adj=0 AND n.clean AND n.copies=1 AND a.amount=
            CASE a.term WHEN 'profit' THEN i.profit ELSE i.parent_profit END
          AND NOT EXISTS(SELECT 1 FROM editions o WHERE (o.sid,o.part)=(p.sid,p.part) AND o.pub IS NULL)
          AND NOT EXISTS(SELECT 1 FROM candidates k WHERE (k.sid,k.part,k.term,k.pub,k.template)=
             (d.sid,d.part,d.term,d.pub,d.template) AND k.amt<>d.amt)
          AND NOT EXISTS(SELECT 1 FROM bounds b WHERE (b.sid,b.part,b.term)=(d.sid,d.part,d.term) AND b.pub IS NULL)
          AND NOT EXISTS(SELECT 1 FROM guards g JOIN mapping9 m ON m.field=g.field WHERE m.term=d.term
             AND g.security_id=d.sid AND g.report_period=concat(year(d.part),'q',quarter(d.part))
             AND g.day=d.pub AND nullif(g.field_guard,'') IS NOT NULL)
          AND NOT EXISTS(SELECT 1 FROM notices t WHERE t.Symbol=left(d.sid,6) AND t.yr IN(year(d.part),year(d.carrier)) AND t.pub=d.pub)
          AND NOT EXISTS(SELECT 1 FROM facts f WHERE (f.security_id,f.part,f.term)=(d.sid,d.part,d.term)
             AND f.starts=d.pub+1 AND (f.route='same_day_amount_conflict' OR f.amount<>d.amt))
          AND NOT EXISTS(SELECT 1 FROM journal j JOIN mapping9 m ON m.field=j.field WHERE m.term=d.term
             AND j.security_id=d.sid AND j.report_period=concat(year(d.part),'q',quarter(d.part)) AND j.disclosure_date=d.pub
             AND (j.status<>'valid' OR j.value IS DISTINCT FROM d.amt))
          AND NOT EXISTS(SELECT 1 FROM scope_events s WHERE s.security_id=d.sid AND s.pub<=d.pub
             AND (s.part=d.part OR s.review_period=d.carrier) AND (s.scope_change OR d.term='parent_profit'))
          AND NOT EXISTS(SELECT 1 FROM events e JOIN mapping9 m ON m.term=d.term WHERE e.security_id=d.sid
             AND (e.stated_period=d.part OR e.stated_period IS NULL AND try_cast(e.CorrectionYear AS INT)=year(d.part))
             AND (e.event_day IS NULL OR e.event_day=d.pub) AND (nullif(e.AccountingSubjectCode,'') IS NULL OR e.AccountingSubjectCode=m.code)))
        SELECT p.*,
          least(p.cutoff,(SELECT min(b.pub) FROM bounds b WHERE (b.sid,b.part,b.term)=(p.sid,p.part,p.term) AND b.pub>p.pub),
            (SELECT min(o.pub) FROM observations9 o WHERE (o.sid,o.part,o.term)=(p.sid,p.part,p.term) AND o.pub>p.pub
                AND (o.copies<>1 OR o.amt IS DISTINCT FROM p.amt OR o.balance_check IS DISTINCT FROM 'pass')),
            (SELECT min(dd.pub) FROM decisions dd WHERE (dd.sid,dd.part,dd.term,dd.template)=(p.sid,p.part,p.term,p.template)
                 AND dd.pub>p.pub),(SELECT min(t.pub) FROM notices t WHERE t.Symbol=left(p.sid,6) AND t.yr=year(p.carrier) AND t.pub>p.pub),
            (SELECT min(s.pub) FROM scope_events s WHERE s.security_id=p.sid AND s.pub>p.pub AND
                 (s.part=p.part OR s.review_period=p.carrier) AND (s.scope_change OR p.term='parent_profit')),
            (SELECT min(n.pub) FROM new_revisions n WHERE n.sid=p.sid AND n.part IN (p.part,p.carrier) AND n.pub>p.pub)) last_day
        FROM nominated p""")


def _evidence(c,r,a,p):
    from .ml_coverage_queue import V5
    from .ml_disclosure_queue import RELEASE as V8, V7
    # Previous published authentic intervals can supply independently frozen components.
    # An older proof is accepted only for a value already present on that exact day.
    c.execute("""CREATE TEMP TABLE intervals AS SELECT sid,part,term,pub,last_day,amt,route,witness,
        true fresh FROM proofs WHERE term IN ('profit','parent_profit') AND template='general_only'
        UNION ALL SELECT sid,part,term,pub,last_day,amt,route,witness,true FROM published
        WHERE term IN ('profit','parent_profit') AND template='general_only'
        UNION ALL SELECT sid,part,term,pub,last_day,amt,'printed_paired_income_comparative',
          witness||'|comparative_balance='||comparative_balance,true FROM income_exceptions""")
    for name,ref in [('annual',a['profit']),('structured',p['structured']),('filing',p['filings'])]:
        o=r.json(ref)['outputs']; bind_ref(c,r,'e_'+name,o['filing_approved_fy' if name=='filing' else 'approved_fy'])
        c.execute('INSERT INTO intervals SELECT sid,part,term,pub,last_day,amt,route,witness,true FROM e_'+name)
    for number,pin in [(5,read(V5)['evidence']),(6,read(V6)['versions']),(7,read(V7)['evidence']),(8,read(V8)['evidence'])]:
        bind_ref(c,r,'old'+str(number),r.json(pin)['outputs']['proofs'])
        c.execute(f"""INSERT INTO intervals SELECT security_id,part,term,pub,last_signal_day,amt,
            'frozen_v{number}_'||route,witness,false FROM old{number} WHERE term IN ('profit','parent_profit')""")
    bind_ref(c,r,'pieces',r.json(read(V4)['periods'])['outputs']['components'])
    vs=r.json(read(V6)['versions'])['outputs']
    bind_ref(c,r,'assess',vs['assessment']);bind_ref(c,r,'general_guards',vs['comparison_guards'])
    c.execute("""CREATE TEMP TABLE scope_blocks AS SELECT security_id,part period,pub,scope_change wide FROM general_guards
        UNION SELECT security_id,review_period,pub,scope_change FROM general_guards
        UNION SELECT security_id,part,first_day,true FROM assess WHERE initial_decision='two_accounting_bases'""")


def _project(c):
    slots=','.join(f"('{family}','{role}','{term}',{part},f.{role}::DECIMAL(32,2),f.{role}_source)"
        for family,term in [('parent','parent_profit'),('net','profit')]
        for role,part in [(family+'0','f.report_period'),(family+'_fy','make_date(year(f.report_period)-1,12,31)'),
                          (family+'4',"last_day(f.report_period-INTERVAL '1 year')")])
    c.execute(f"""CREATE TEMP TABLE slots AS SELECT f.month_key,f.ord,f.security_id sid,f.stock_code,
        f.report_period carrier,f.trade_date,f.price_volume_valid,f.first_disclosure,f.h0_tick,f.kind,
        f.timely AND f.admit AND f.main_matches AND f.first_disclosure<f.trade_date::DATE
        AND f.trade_date::DATE-f.report_period BETWEEN 0 AND 250 AND f.kind='general_only'
        AND f.security_id=f.stock_code AND (x.family='net' OR NOT f.parent_block) admit,x.*,
        k.amount piece_amount,k.pub piece_pub,k.starts,k.compatible,k.route piece_route,k.member,k.locator,k.witness piece_witness
        FROM frozen f CROSS JOIN LATERAL (VALUES {slots}) x(family,role,term,part,old_amt,source)
        LEFT JOIN pieces k ON (k.security_id,k.period,k.tick,k.role)=(f.security_id,f.report_period,f.h0_tick,x.role)
        WHERE month(f.report_period)<>12 OR x.role IN ('parent0','net0');
        CREATE TEMP TABLE selected_keys AS SELECT DISTINCT sid,part,term FROM slots;
        CREATE TEMP TABLE evidence AS SELECT DISTINCT e.* FROM intervals e SEMI JOIN selected_keys USING(sid,part,term)
          WHERE pub>=part AND isfinite(amt) AND nullif(witness,'') IS NOT NULL AND nullif(route,'') IS NOT NULL;
        CREATE TEMP TABLE matching AS SELECT s.month_key,s.ord,s.role,e.amt,e.pub,e.last_day,e.route,e.witness,
            e.fresh FROM slots s JOIN evidence e ON (s.sid,s.part,s.term)=(e.sid,e.part,e.term)
            AND e.pub<s.trade_date::DATE AND (e.last_day IS NULL OR s.trade_date::DATE<=e.last_day)
            WHERE (s.old_amt IS NULL AND e.fresh OR s.old_amt=e.amt) AND
             (s.piece_amount IS NULL OR s.piece_amount=e.amt OR e.pub>s.piece_pub)
             AND (s.piece_route IS DISTINCT FROM 'same_day_amount_conflict' OR e.pub>=s.starts)
             AND (s.piece_route IS DISTINCT FROM 'version_expired' OR e.pub+1>=s.starts)
        UNION ALL SELECT month_key,ord,role,piece_amount,piece_pub,trade_date::DATE,
            'frozen_statement_piece',concat_ws('|',piece_route,member,locator,piece_witness),false FROM slots
            WHERE piece_amount=old_amt AND compatible AND piece_pub>=part AND piece_pub<trade_date::DATE
            AND piece_witness IS NOT NULL AND piece_route NOT IN ('same_day_amount_conflict','version_expired');
        CREATE TEMP TABLE selected AS WITH unique_value AS (SELECT month_key,ord,role,
            count(DISTINCT amt) vals FROM matching GROUP BY 1,2,3),
        ranked AS (SELECT m.*,row_number() OVER(PARTITION BY m.month_key,m.ord,m.role ORDER BY
            m.pub DESC,m.fresh DESC,(m.route='{ROUTE}') DESC,m.route,m.witness) rn FROM matching m)
        SELECT s.*,m.amt,m.pub,m.last_day,m.route,m.witness,
            CASE WHEN NOT coalesce(s.admit,false) THEN 'report_or_parent_clock_blocked'
             WHEN s.compatible IS FALSE THEN 'incompatible_period_template'
             WHEN EXISTS(SELECT 1 FROM scope_blocks g WHERE g.security_id=s.sid AND g.period IN (s.carrier,s.part)
                 AND g.pub<s.trade_date::DATE AND (g.wide OR s.family='parent')) THEN 'scope_or_ownership_block'
             WHEN u.vals>1 THEN 'competing_active_amounts'
             WHEN m.amt IS NULL AND s.old_amt IS NOT NULL THEN 'frozen_amount_without_matching_dated_provenance'
             WHEN m.amt IS NULL THEN 'missing_dated_component' ELSE 'approved' END status
        FROM slots s LEFT JOIN ranked m ON (s.month_key,s.ord,s.role)=(m.month_key,m.ord,m.role) AND m.rn=1
        LEFT JOIN unique_value u ON (u.month_key,u.ord,u.role)=(s.month_key,s.ord,s.role)""")
    c.execute("""CREATE TEMP TABLE bundles AS SELECT month_key,ord,sid security_id,stock_code,trade_date,carrier report_period,
        price_volume_valid,family,first_disclosure,
        max(amt) FILTER(WHERE role IN ('parent0','net0')) current_amount,
        max(amt) FILTER(WHERE role IN ('parent_fy','net_fy')) fy_amount,
        max(amt) FILTER(WHERE role IN ('parent4','net4')) prior_amount,
        greatest(first_disclosure,max(pub)) pub,min(last_day) last_day,
        string_agg(role||'='||route,'|' ORDER BY role) route,
        string_agg(role||'='||part::VARCHAR||'@'||pub::VARCHAR||'@'||witness,' || ' ORDER BY role) witness,
        bool_and(status='approved') ok,string_agg(role||'='||status,'|' ORDER BY role) outcome,
        CASE month(carrier) WHEN 12 THEN current_amount ELSE current_amount+fy_amount-prior_amount END new_value
        FROM selected GROUP BY month_key,ord,sid,stock_code,trade_date,carrier,price_volume_valid,family,first_disclosure;
        CREATE TEMP TABLE approved AS SELECT * EXCLUDE(family,ok,outcome),
          CASE family WHEN 'parent' THEN 'parent_profit_ttm_cny' ELSE 'consolidated_profit_ttm_cny' END field
          FROM bundles WHERE ok AND isfinite(new_value);
        CREATE TEMP TABLE review AS SELECT security_id,report_period,family,outcome,count(*) all_days,
          count_if(price_volume_valid) eligible_days,min(trade_date::DATE) first_day,max(trade_date::DATE) last_day
          FROM bundles GROUP BY ALL""")
    if c.sql("""SELECT count(*) FROM (SELECT month_key,ord,field FROM approved GROUP BY ALL HAVING count(*)<>1)
          UNION ALL SELECT count(*) FROM approved WHERE pub>=trade_date::DATE OR last_day<trade_date::DATE
          OR nullif(witness,'') IS NULL OR nullif(route,'') IS NULL""").fetchall()!=[(0,),(0,)]:
        raise ValueError('Profit patch contains a competing or out-of-interval value')


def publish_profit(settings,queue_ref):
    r=PublicationReader(settings);q=r.json(queue_ref);v=read(V9);a=read(ANNUAL);pilot=read(PILOT)
    if q['dependencies']['parent']!=a['panel']:
        raise ValueError('Profit target queue does not use the current annual baseline')
    eng={n:sha256(Path(__file__).with_name(n+'.py')) for n in ('target_recovery_profit','annual_recovery_profit',
         'financial_repair_pages','financial_filing_subjects','ml_complete_field_repairs','ml_complete_evidence',
         'profit_pilot_structured','profit_pilot_filings','profit_pilot_queue')}
    source_engine=dict(helpers={k:z for k,z in eng.items() if k in ('annual_recovery_profit','ml_complete_field_repairs',
                    'financial_repair_pages','financial_filing_subjects','profit_pilot_filings')},source=fingerprint([inspect.getsource(f) for f in
                    (_sources,_originals,_scan,_table_pairs,_whole_caption,_columns)]+[SOURCE_COLUMNS,TERMS,REPORT_NAMES]))
    source_deps=dict(queue=queue_ref,original_engine=source_engine,filings=v['filings'],directory=v['directory'],v9_evidence=v['evidence'],
        financial=r.json(v['evidence'])['dependencies']['financial'],history=read(V4)['history'])
    root=settings.reports/NAME
    def connect(out):
        return duckdb.connect(config={'threads':2,'memory_limit':'1800MB','temp_directory':str(out/'scratch')})
    def inspect_originals(out):
        with connect(out) as c:
            f=_sources(c,r,q,v)
            _originals(c,r,v,f)
            file=out/'original_pairs.parquet';save(c,'FROM original_pairs ORDER BY sid,carrier,pub,doc_id,term,side',file)
            return {'original_pairs':file},{'documents':c.sql('SELECT count(DISTINCT doc_id) FROM original_pairs').fetchone()[0]}
    extracts=root/'profit_originals'/fingerprint(source_deps)
    with exclusive_file_lock(settings.state/(NAME+'-profit.lock')):
        checkpoint(settings,r,extracts,source_deps,inspect_originals)
        originals_ref=file_reference(settings,extracts/'manifest.json')
        deps=dict(**source_deps,engine=eng,originals=originals_ref,annual=a['profit'],v9_panel=v['panel'],
                  pilot_structured=pilot['structured'],pilot_filings=pilot['filings'],pieces=read(V4)['periods'],
                  parent_versions=read(V6)['versions'],schema='target_profit_pit_v1')
        folder=root/'profit'/fingerprint(deps)
        def produce(out):
            with connect(out) as c:
                _sources(c,r,q,v)
                bind_ref(c,r,'original_pairs',r.json(originals_ref)['outputs']['original_pairs'])
                _candidates(c);_version_gates(c,r,v);_income_exceptions(c)
                print('Target profit interval review complete',flush=True)
                _freeze_days(c,r,v);_evidence(c,r,a,pilot);_project(c)
                specs={'approved':'FROM approved ORDER BY month_key,ord,field','review':'FROM review ORDER BY ALL',
                    'decisions':"""FROM decisions WHERE route IN ('printed_target_income_statement','target_dated_native_income','target_verified_offering_fy')
                                  ORDER BY sid,part,term,pub,carrier""",
                    'components':"""SELECT DISTINCT sid,carrier,term,part,role,old_amt,source,amt,pub,last_day,route,witness,
                        status,min(trade_date::DATE) first_signal,max(trade_date::DATE) last_signal,count(*) AS signal_days
                        FROM selected GROUP BY ALL ORDER BY sid,carrier,term,role,first_signal""",
                    'original_pairs':'FROM original_pairs ORDER BY sid,carrier,pub,doc_id,term,side',
                    'paired_income_reviews':'FROM income_exceptions ORDER BY sid,part,term,pub,carrier,witness'}
                paths={k:out/(k+'.parquet') for k in specs}
                for k,sql in specs.items():save(c,sql,paths[k])
                stats=dict(c.sql("""SELECT field,count(*) FROM approved GROUP BY field""").fetchall())
                stats.update(eligible_days=c.sql('SELECT count(DISTINCT(month_key,ord)) FROM approved WHERE price_volume_valid').fetchone()[0],
                      reports=c.sql('SELECT count(DISTINCT(security_id,report_period)) FROM approved').fetchone()[0])
                return paths,stats
        checkpoint(settings,r,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')
