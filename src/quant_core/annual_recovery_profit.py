"""Read each frozen cohort's signed annual income statement and bounded fiscal-year versions."""
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from decimal import Decimal
from pathlib import Path
import re

import duckdb

from .annual_recovery_queue import NAME
from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .financial_disclosure import compact, HEADING
from .financial_filing_campaign import date_evidence
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_equity_bridge import _receipt_stores
from .ml_complete_field_repairs import _check_cell, _layout, _heading, _number, _row_labels, _wrapped_cents
from .ml_complete_layouts import cash_basis
from .ml_complete_filings import quarter_end
from .ml_complete_queue import bind_ref, read, RELEASE as V9
from .ml_disclosure_evidence import public_rows
from .ml_disclosure_queue import V4
from .ml_finance_history import SECTORS
from .profit_pilot import RELEASE as PILOT
from .profit_pilot_filings import _receipt
from .profit_pilot_structured import _version_gates
from .published_experiments import PublicationReader
from .style_coverage_sources import bind
from .style_panel import save


DIRECT='printed_annual_recovery_current'
LATER='annual_recovery_verified_later_package'
TERMS={'profit':'net_profit','parent_profit':'parent_profit'}
CAS=re.compile(r'(?:遵循|按照|执行|根据)(?:了|中国|财政部(?:颁布|发布)的|《)*企业会计准则|按照中国会计准则编制的合并财务报表')
CNY=re.compile(r'(?:记账本位币|列报货币)(?:为|是)人民币|人民币(?:元)?(?:为|作为)(?:记账本位币|列报货币)|(?:财务报表|金额|货币单位)[^。]{0,32}人民币(?:元|列示)')
GROUP_CNY=re.compile(r'本(?:公司|集团)(?:的)?记账本位币(?:和|及|与)编制本财务报表所采用的货币均为人民币')
UNIT=re.compile(r'(?:金额)?单位(?:[:：]|均为|为)?(?:人民币)?(百万元|万元|千元|元)')


def _identity_page(doc,bodies,sid):
    """Separate issuer identification from securities mentioned in glossaries, investments and notes."""
    code=sid[:6]
    for n,body in enumerate(bodies[:35],1):
        if code not in body:
            continue
        raw_lines=[line for line in doc[n-1].get_text(sort=True).splitlines() if compact(line)]
        lines=[compact(line) for line in raw_lines]
        sorted_body=''.join(lines)
        profile=any(token in sorted_body for token in ('公司的中文名称','公司中文名称','公司信息','公司基本情况','公司简介',
                                                        '股票上市证券交易所','公司股票简况','公司股票情况','股票种类'))
        for i,line in enumerate(lines):
            # Qualifying contexts are the issuer's explicitly labelled cover, its company
            # information row (possibly also listing B/H shares), or an A-share exchange row.
            if n<=2 and re.match(r'^(?:证券代码|股票代码|公司代码):?'+code+r'(?!\d)',line):
                return n
            field=re.search(r'(?:股票代码|证券代码):?\s*'+code+r'(?!\d)',raw_lines[i].replace('：',':'))
            if field and (re.match(r'^股票简称.{1,30}股票代码',line) or
                profile and not raw_lines[i][:field.start()].strip() and '交易所股票代码' not in line):
                return n
            if profile and re.fullmatch(r'股票代码|证券代码',line) and i+1<len(lines) and re.match(code+r'(?!\d)',lines[i+1]):
                return n
            if profile and re.match(r'^A股(?:上海|深圳)证券交易所',line) and re.search(r'(?<!\d)'+code+r'(?!\d)',line):
                return n
    return None


def _annual_layout(places,end):
    """Normalize only explicit full-year header synonyms inside a known annual statement."""
    names={'本年发生额':'本期发生额','上年发生额':'上期发生额','本年数':'本期数','上年数':'上期数',
           '本年累计金额':'本期金额','上年累计金额':'上期金额'}
    anchors=[]
    consumed=set()
    for x,y,right,text in places:
        label=re.sub(r'\((?:经重述|已重述|经重列|经审计|未经审计)\)$','',text)
        label=label.replace('净(亏损)/利润','净利润')
        # Some PDFs put the prior and current year on slightly staggered baselines.
        match=re.fullmatch(r'(?:附注[一二三四五六七八九十]*)?(20\d{2})年',label)
        if match and int(match[1]) in (end.year-1,end.year):
            label=match[1]+'年度'
        if ('净利润(' in label and ')' not in label and '归属' not in label.split('净利润(')[0]
                and re.match(r'^[一二三四五六七八九十][、.]净利润\(',label)):
            tails=[(yy,rr,t) for xx,yy,rr,t in places if 0<yy-y<=28 and xx<=right and xx>=x-38
                   and re.fullmatch(r'(?:号|负号|[-－—“”"])*填列\)',t)]
            if len(tails)==1:
                yy,rr,tail=tails[0]
                anchors.append((x,(y+yy)/2,max(right,rr),label+tail))
                continue
        if re.fullmatch(r'(?:1[.、])?归属于母公司(?:股东|所有者)的(?:净)?',label):
            # Some printers put the number beside the second line, others centre
            # it between the two. Never allow the suffix by itself to become total net profit.
            tails=[(xx,yy,rr,t) for xx,yy,rr,t in places if 0<yy-y<=28 and x-38<=xx<right and
                   ((label.endswith('净') and t=='利润') or (label.endswith('的') and t in ('净利润','净(亏损)/利润')))]
            if len(tails)==1:
                _,yy,rr,t=tails[0]
                joined=label+t.replace('净(亏损)/利润','净利润')
                anchors.extend([(x,(y+yy)/2,max(right,rr),joined),(x,yy,max(right,rr),joined)])
                # A consumed ownership suffix cannot independently identify the total net profit.
                xx,yy,rr,t=tails[0]
                consumed.add((xx,yy,rr,t.replace('净(亏损)/利润','净利润')))
                continue
        anchors.append((x,y,right,names.get(label,label)))
    return [row for row in anchors if row not in consumed]


def _four_col_current(places,year):
    """Bind a two-level full-year header to four separate scope columns, all on one page."""
    values=defaultdict(set)
    titles=[y for _,y,_,t in places if t in ('合并及公司利润表','合并及母公司利润表')]
    if len(titles)!=1:
        return values
    start=titles[0]
    headers=[(x,y,z,t) for x,y,z,t in places if start<y<start+95]
    units={m for _,_,_,t in headers for m in UNIT.findall(t)}
    if units!={'元'} or not any('人民币元' in t for _,_,_,t in headers):
        return values
    symbols={'本年数':'current','本期数':'current','上年数':'prior','上期数':'prior',
             f'{year}年度':'current',f'{year-1}年度':'prior'}
    years=[((x+z)/2,y,symbols[t]) for x,y,z,t in headers if t in symbols]
    scopes=sorted(((x+z)/2,y,t) for x,y,z,t in headers if t in ('合并','公司','母公司'))
    if len(years)!=2 or len(scopes)!=4 or {v[2] for v in years}!={'current','prior'} or abs(years[0][1]-years[1][1])>5:
        return values
    if max(y for _,y,_ in scopes)-min(y for _,y,_ in scopes)>4:
        return values
    groups=[]
    for i,(column,y,name) in enumerate(scopes):
        px,py,period=min(years,key=lambda point:abs(point[0]-column))
        if not 0<y-py<=25:
            return values
        groups.append((period,name,i))
    for px,py,period in years:
        pair=[(scopes[i][0],s) for p,s,i in groups if p==period]
        if len(pair)!=2 or {t for _,t in pair} not in ({'合并','公司'},{'合并','母公司'}):
            return values
        if not pair[0][0]<px<pair[1][0]:
            return values
    idx=next(i for p,s,i in groups if p=='current' and s=='合并')
    lower=max(y for _,y,_ in scopes)
    top=min((y for _,y,_,t in places if y>lower and _heading(t)),default=float('inf'))
    for term,field in TERMS.items():
        for right,y in _row_labels(places,field,term):
            if not lower<y<top:
                continue
            row=sorted((x,cy,z,amt) for x,cy,z,t in places if x>right and abs(cy-y)<=4
                       and (amt:=_number(t,1)) is not None)
            if len(row)!=4 or max(v[1] for v in row)-min(v[1] for v in row)>2.5:
                continue
            if any(min(range(4),key=lambda j:abs((x+z)/2-scopes[j][0]))!=i for i,(x,_,z,_) in enumerate(row)):
                continue
            x,cy,z,amt=row[idx]
            if not _wrapped_cents(places,x,cy,z):
                values[term].add(amt)
    return values


def _read_annual(job):
    """Only trust an original if the native row, physical year, PDF identity, CAS and CNY agree."""
    import fitz
    sid,part,pub,did,url,path,digest,received,expected,prior_cells=job
    def result(term,status,amount=None,page=None,header=None,identity=None,cny=None,cas=None):
        return dict(sid=sid,part=str(part),pub=str(pub),doc_id=did,url=url,sha=digest,received=received,
                    term=term,amount=amount,pdf_page=page,header_page=header,identity_page=identity,
                    cny_page=cny,cas_page=cas,status=status)
    with fitz.open(path) as doc:
        fitz.TOOLS.mupdf_display_warnings(False)
        fitz.TOOLS.mupdf_display_errors(False)
        fitz.TOOLS.mupdf_warnings()
        # Most annuals present the company identity and accounting bases on early/financial pages.
        # Extract native text once. Use positioned cells only for the actual income statement.
        texts=[p.get_text() for p in doc]
        bodies=[compact(t) for t in texts]
        headings=set()
        for n,body in enumerate(bodies,1):
            if '合并利润表' in body:
                for line in texts[n-1].splitlines():
                    match=HEADING.fullmatch(compact(line))
                    if match and match[1]=='合并' and match[2]=='利润表':
                        headings.add(n);break
        # Same-SHA signed cells already passed the immutable V9 gates for this very document.
        # They can corroborate its identity/basis where a bilingual or group/company heading is atypical.
        prior_ok=bool(prior_cells) and all(v['sha']==digest and v['scope']=='consolidated' for v in prior_cells)
        identity=_identity_page(doc,bodies,sid)
        if not identity and not prior_ok:
            return [result(t,'annual_issuer_not_verified') for t in TERMS]
        cny=next((n for n,s in enumerate(bodies,1) if CNY.search(s) or GROUP_CNY.search(s) or cash_basis(s) or
            re.search(r'本(?:公司|集团)(?:之|的)?(?:记账|记帐)本位币[为系是:]人民币|以人民币(?:作为|为)(?:本公司|本集团)的记账本位币|'
                      r'(?:财务报表|记账本位币).{0,9}(?:统一折算|折算|换算|列示)为人民币',s)),None)
        if not cny:
            for n,s in enumerate(bodies,1):
                if '人民币' in s and ('记账本位币' in s or '本位币' in s):
                    txt=compact(doc[n-1].get_text(sort=True))
                    if CNY.search(txt) or GROUP_CNY.search(txt) or cash_basis(txt):
                        cny=n;break
        cas=next((n for n,s in enumerate(bodies,1) if CAS.search(s)),None)
        foreign=any(re.search(r'本(?:公司|集团|合并)?财务报表(?:乃|系|是)?(?:按照|根据)(?:香港|国际)财务报告准则',s) for s in bodies)
        if foreign or not cas and not prior_ok:
            return [result(t,'annual_accounting_basis_unverified') for t in TERMS]
        found=defaultdict(set)
        for old in prior_cells:
            if old['term'] in TERMS and old['unit']=='元':
                found[old['term']].add((old['amt'],old['page'],old['page']))
        positions={}
        if any(f'{part.year}{ending}' in ''.join(bodies[:3]) for ending in ('年年度报告','年度报告','年年报')):
            for n,body in enumerate(bodies,1):
                if '合并及公司利润表' not in body and '合并及母公司利润表' not in body:
                    continue
                vals=_four_col_current(_annual_layout(_layout(doc[n-1]),part),part.year)
                for term,amounts in vals.items():
                    if len(amounts)==1 and next(iter(amounts)) in expected.get(term,set()):
                        found[term].add((next(iter(amounts)),n,n))
        for hd in sorted(headings):
            lines=doc[hd-1].get_text(sort=True).splitlines()
            start=next((i for i,l in enumerate(lines) if (m:=HEADING.fullmatch(compact(l))) and m[1]=='合并' and m[2]=='利润表'),None)
            if start is None:
                continue
            header=compact(''.join(lines[max(0,start-2):start+15]))
            # The financial report's fiscal year is also printed on the issuer's signed
            # cover. Require a fiscal-year pair or an explicit current/prior role pair;
            # _check_cell separately verifies the actual positioned header and selected amount.
            cover=''.join(bodies[:3])
            cny_in_table='人民币元' in header or bool(re.search(r'币种[:]?人民币',header))
            yuan=set(UNIT.findall(header))
            if any(compact(l) in ('人民币元','(人民币元)') for l in lines[start:start+12]):
                yuan.add('元')
            if yuan!={'元'} or not (cny or cny_in_table or prior_ok):
                continue
            explicit_years=all(str(y)+'年' in header for y in (part.year,part.year-1))
            signed_year=bool(re.search(fr'{part.year}年(?:年度|度)?报告|{part.year}年度报告',cover)
                             or f'{part.year}年度' in header or f'{part.year}年12月31日' in header)
            if not (explicit_years or signed_year and re.search(r'本(?:年|期)',header) and re.search(r'上(?:年|期)',header)):
                continue
            for n in range(hd,min(len(doc),hd+4)+1):
                if '净利润' not in bodies[n-1] and '净(亏损)/利润' not in bodies[n-1]:
                    continue
                for p in range(max(1,n-4),n+1):
                    if p not in positions:
                        positions[p]=_annual_layout(_layout(doc[p-1]),part)
                layouts={p:positions[p] for p in range(max(1,n-4),n+1)}
                for term in TERMS:
                    for amt in expected.get(term,()):
                        cell=dict(term=term,amt=str(amt),page=n,unit='元',side='current',part=str(part))
                        reason,physical=_check_cell(cell,part,layouts)
                        if reason is None and physical==amt:
                            found[term].add((amt,n,hd))
        if re.search('cannot find object in xref|cannot find startxref|broken document',fitz.TOOLS.mupdf_warnings(),re.I):
            return [result(t,'unreadable_original') for t in TERMS]
        output=[]
        for term in TERMS:
            matches=found[term]
            if len({v[0] for v in matches})!=1:
                output.append(result(term,'ambiguous_or_missing_current_profit',identity=identity,cny=cny,cas=cas))
                continue
            amt,n,hd=min(matches,key=lambda x:(x[1],x[2]))
            output.append(result(term,'located_signed_current',amt,n,hd,identity,cny,cas))
        return output


def _bind_inputs(c,reader,queue,pins):
    bind_ref(c,reader,'scope',queue['outputs']['scope'])
    if c.execute('SELECT count(*),count(DISTINCT(sid,part)),count(DISTINCT(sid,part,carrier,term)) FROM scope').fetchone()!=(690,196,690):
        raise ValueError('Annual recovery scope differs from the frozen first cohort')
    history=reader.json(read(V4)['history']);catalog=reader.json(history['dependencies']['catalog']);wide=reader.json(catalog['dependencies']['wide'])
    defs={v['id']:v for v in reader.json(catalog['outputs']['fields'])}
    for code,name in [('B002000000','净利润'),('B002000101','归属于母公司所有者的净利润')]:
        f=defs['csmar.FS_Comins.'+code]
        if f['name']!=name or f['unit']!='元' or not f['source_definitions']:
            raise ValueError('Unverified annual profit subject')
    evidence=reader.json(pins['evidence']);filing=reader.json(pins['filings'])
    for name,key in [('structured_decisions','decisions'),('structured_dates','main_dates')]:
        bind_ref(c,reader,name,evidence['outputs'][key])
    bind_ref(c,reader,'published_proofs',evidence['outputs']['proofs'])
    bind_ref(c,reader,'structured_events',catalog['events'])
    bind_ref(c,reader,'traces',filing['outputs']['traces']);bind_ref(c,reader,'cells',filing['outputs']['cells'])
    bind(c,'structured_versions_source',[reader.file(x['file']) for x in reader.json(evidence['dependencies']['financial'])['partitions']])
    bind(c,'csmar_annual_source',[reader.file(x['parquet']) for x in wide['parts']['FS_Comins'].values()])
    sector=[]
    for prefix in SECTORS.values():
        for suffix in ('bas','ins','scfd','scfi'):
            name=prefix+suffix
            bind(c,name,[reader.file(x['parquet']) for x in wide['parts'][name].values()])
            sector.append(f"SELECT Stkcd sid,EndDate::DATE part FROM {name} WHERE Typrep='A'")
    c.execute('CREATE TEMP TABLE sector AS SELECT DISTINCT * FROM ('+' UNION ALL '.join(sector)+')')
    c.execute("""CREATE TEMP TABLE annual_cohort AS SELECT sid,part,min(first_pub) first_pub,max(hi) hi
        FROM scope GROUP BY 1,2 HAVING count(DISTINCT first_pub)=1;
        CREATE TEMP TABLE years AS SELECT sid,part,first_pub,hi,x.term FROM annual_cohort
        CROSS JOIN (VALUES ('profit'),('parent_profit')) x(term);
        CREATE TEMP TABLE ann_native AS SELECT Stkcd sid,Accper::DATE part,IfCorrect,DeclareDate,
            B002000000::DECIMAL(32,2) net,B002000101::DECIMAL(32,2) parent,src_member,src_start
            FROM csmar_annual_source WHERE Typrep='A' AND Stkcd IN(SELECT left(sid,6) FROM scope)
            QUALIFY count(*) OVER(PARTITION BY Stkcd,Accper)=1;
        CREATE TEMP TABLE ann_versions AS SELECT security_id sid,report_end::DATE part,announced_on::DATE pub,
            net_profit::DECIMAL(32,2) net,parent_profit::DECIMAL(32,2) parent,if_adjusted adj,
            version_id,retrieved_at::VARCHAR received,count(*) OVER(PARTITION BY security_id,report_end,announced_on) copies,
            (stock_code=security_id AND same_day_contents=1 AND balance_check='pass' AND
            reported_unit IN ('元','unspecified_by_supplier') AND reported_currency IN ('CNY','unspecified_by_supplier')
            AND accounting_standard IN ('PRC_CAS','unspecified_by_supplier') AND
            statement_package='balance_instant_income_and_cashflow_ytd_candidates') IS TRUE clean
            FROM structured_versions_source WHERE security_id IN(SELECT sid FROM scope)""")
    if c.execute('SELECT count(*) FROM years').fetchone()[0]!=392:
        raise ValueError('Missing or duplicate original annual disclosure date')
    return filing


def _documents(c,reader,pins,filing):
    directory=reader.json(reader.json(pins['directory'])['outputs']['directory'])['documents']
    scope={(s,p):(first,hi) for s,p,first,hi in c.execute('FROM annual_cohort').fetchall()}
    trace={did:(sha,url) for did,sha,url in c.execute('SELECT id,sha,url FROM traces WHERE sid IN (SELECT sid FROM scope)').fetchall()}
    pre=defaultdict(list)
    for did,t,amt,w in c.execute("""SELECT c.doc_id,c.term,c.amt,c.witness FROM cells c
        JOIN structured_decisions d ON (d.sid,d.part,d.term,d.pub,d.amt,d.carrier,d.route,d.template,d.witness)=
            (c.sid,c.part,c.term,c.pub,c.amt,c.carrier,c.route,c.template,c.witness) AND d.decision='accepted'
        JOIN published_proofs v ON (v.sid,v.part,v.term,v.pub,v.amt,v.carrier,v.route,v.template,v.witness)=
            (c.sid,c.part,c.term,c.pub,c.amt,c.carrier,c.route,c.template,c.witness)
        WHERE c.sid IN(SELECT sid FROM scope) AND c.term IN('profit','parent_profit','assets','liabilities','parent_equity')
        AND c.template='general_only' AND c.entity IS NULL AND c.route='printed_current' AND c.part=c.carrier""").fetchall():
        loc,unit,sc,*_=w.split('|')
        digest,pn=loc.split('@')
        pre[did].append(dict(term=t,amt=amt,page=int(pn),sha=digest,unit=unit,scope=sc))
    expected=defaultdict(lambda:defaultdict(set))
    for sid,part,net,parent in c.execute("""SELECT DISTINCT a.sid,a.part,v.net,v.parent FROM annual_cohort a
        JOIN ann_versions v USING(sid,part) WHERE v.pub>=a.first_pub AND v.pub<a.hi AND v.clean AND v.copies=1
        UNION SELECT a.sid,a.part,s.net,s.parent FROM annual_cohort a JOIN ann_native s ON s.sid=left(a.sid,6) AND s.part=a.part""").fetchall():
        for term,amt in [('profit',net),('parent_profit',parent)]:
            if amt is not None:
                expected[sid,part][term].add(amt)
    stores=_receipt_stores(reader,pins,filing)
    jobs={}
    for x in directory:
        part=quarter_end(x.get('quarter'));key=x['symbol'],part
        if (key not in scope or x['kind'] not in ('report','corrected_report') or not date_evidence(x) or
                any(v in x['title'] for v in ('英文','摘要','正文'))):
            continue
        pub=date.fromisoformat(x['announced_on'])
        if not scope[key][0]<=pub<scope[key][1]:
            continue
        did=fingerprint([key[0],str(pub),x['url']])
        if did in jobs:
            continue
        if did not in trace or trace[did][1]!=x['url'] or not trace[did][0]:
            raise ValueError('Frozen first-cohort annual original is absent from filing trace')
        digest=trace[did][0];path,received=_receipt(reader,stores,did,digest,x['url'])
        jobs[did]=(*key,pub,did,x['url'],str(path),digest,received,dict(expected[key]),pre.get(did,[]))
    if {j[:2] for j in jobs.values()}!=set(scope):
        raise ValueError('An annual has no local regular report at all')
    return list(jobs.values())


def nominate(c):
    c.execute(f"""CREATE TEMP TABLE audited_pairs AS SELECT a.*,coalesce(n.net=p.net AND n.parent=p.parent,false) native_pair,
        n.src_member||'@'||n.src_start::VARCHAR native_witness,p.version_id AS first_version,
        p.parent first_parent,p.net first_net,h.hi
        FROM annual_pages a JOIN annual_cohort h USING(sid,part)
        JOIN ann_versions p ON p.sid=a.sid AND p.part=a.part AND p.pub<=a.pub AND p.pub>=h.first_pub
        LEFT JOIN ann_native n ON n.sid=left(a.sid,6) AND n.part=a.part
        WHERE a.status='located_signed_current' AND a.received IS NOT NULL AND p.clean AND p.copies=1 AND p.adj=0
          AND p.pub=(SELECT max(v.pub) FROM ann_versions v WHERE v.sid=a.sid AND v.part=a.part AND v.pub<=a.pub AND v.adj=0)
          AND a.amount=CASE a.term WHEN 'profit' THEN p.net ELSE p.parent END
          AND NOT EXISTS(SELECT 1 FROM sector s WHERE s.sid=left(a.sid,6) AND s.part=a.part);
        CREATE TEMP TABLE structured_candidates AS SELECT sid,part,term,pub,amount AS amt,part carrier,
           'general_only' AS template,NULL::VARCHAR entity,'{DIRECT}' route,
           concat_ws('|',sha||'@'||pdf_page::VARCHAR,'元','consolidated','ytd',url,
              'original='||first_version,'header='||header_page::VARCHAR,'native='||native_witness) witness,
           received,hi cutoff FROM audited_pairs
        UNION ALL SELECT a.sid,a.part,a.term,p.pub,a.amount,k.carrier,'general_only',NULL,'{LATER}',
            concat_ws('|',a.sha||'@'||a.pdf_page::VARCHAR,'元','consolidated','ytd',a.url,
                'original='||a.first_version,'first_pub='||a.pub::VARCHAR,'annual_observation='||p.version_id,
                'carrier='||k.carrier::VARCHAR,'carrier_edition='||m.version_id,'annual_native='||a.native_witness,
                'carrier_native='||n.src_member||'@'||n.src_start::VARCHAR),
            greatest(a.received,p.received,m.received),k.hi
        FROM audited_pairs a JOIN (SELECT DISTINCT sid,part,carrier,carrier_pub,hi FROM scope) k USING(sid,part)
        JOIN ann_versions p ON (p.sid,p.part,p.pub)=(a.sid,a.part,k.carrier_pub) AND p.clean AND p.copies=1 AND p.adj=1
        JOIN ann_versions m ON (m.sid,m.part,m.pub)=(k.sid,k.carrier,p.pub) AND m.clean AND m.copies=1 AND m.adj=0
        JOIN ann_native n ON n.sid=left(k.sid,6) AND n.part=k.carrier AND n.net=m.net AND n.parent=m.parent
        WHERE a.native_pair AND a.pub<p.pub AND p.pub<k.hi AND p.pub>=k.carrier
          AND (p.net,p.parent)=(a.first_net,a.first_parent) AND year(k.carrier)=year(a.part)+1
          AND NOT EXISTS (SELECT 1 FROM sector t WHERE t.sid=left(k.sid,6) AND t.part=k.carrier)
          AND NOT EXISTS (SELECT 1 FROM ann_versions v WHERE (v.sid,v.part)=(a.sid,a.part) AND
              (v.pub IS NULL OR v.pub BETWEEN a.pub AND p.pub AND
              (NOT v.clean OR v.copies<>1 OR (v.net,v.parent) IS DISTINCT FROM (p.net,p.parent))))
          AND NOT EXISTS (SELECT 1 FROM structured_decisions d WHERE (d.sid,d.part,d.term)=(a.sid,a.part,a.term)
             AND d.pub BETWEEN a.pub AND p.pub AND (d.amt<>a.amount OR d.decision IN
             ('same_day_disagreement','known_issuer_conflict','accounting_basis_guard','comparative_scope_change','undated_revision')))
          AND NOT EXISTS (SELECT 1 FROM structured_events e WHERE e.security_id=k.sid
             AND (e.stated_period=k.part OR e.stated_period IS NULL AND try_cast(e.CorrectionYear AS INT)=year(k.part))
             AND (e.event_day IS NULL OR e.event_day BETWEEN a.pub AND p.pub)
             AND (nullif(e.AccountingSubjectCode,'') IS NULL OR e.AccountingSubjectCode=
                CASE a.term WHEN 'profit' THEN 'B002000000' ELSE 'B002000101' END))""")


def publish_profit(settings,queue_ref):
    """Publish field-level fiscal-year intervals only, without changing the V9 or pilot panels."""
    reader=PublicationReader(settings);pins=read(V9);pilot=read(PILOT);queue=reader.json(queue_ref)
    deps=dict(queue=queue_ref,panel=pins['panel'],filings=pins['filings'],directory=pins['directory'],
              financial=pins['evidence'],history=read(V4)['history'],pilot_structured=pilot['structured'],
              implementation={n:sha256(Path(__file__).with_name(n+'.py')) for n in
                 ('annual_recovery_profit','ml_complete_field_repairs','profit_pilot_structured','ml_complete_evidence',
                  'profit_pilot_filings','ml_complete_equity_bridge')})
    folder=settings.reports/NAME/'profit'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config={'threads':2,'memory_limit':'1200MB','temp_directory':str(out/'scratch')}) as c:
            filing=_bind_inputs(c,reader,queue,pins)
            jobs=_documents(c,reader,pins,filing)
            print(f'Annual signed originals: {len(jobs)}',flush=True)
            pages=[]
            with ProcessPoolExecutor(max_workers=3) as pool:
                for i,checked in enumerate(pool.map(_read_annual,jobs),1):
                    pages.extend(checked)
                    if i%30==0:print(f'Inspected {i}/{len(jobs)} original annual reports',flush=True)
            public_rows(c,pages,'annual_pages',dict(sid='VARCHAR',part='DATE',pub='DATE',doc_id='VARCHAR',
                url='VARCHAR',sha='VARCHAR',received='VARCHAR',term='VARCHAR',amount='DECIMAL(32,2)',
                pdf_page='INTEGER',header_page='INTEGER',identity_page='INTEGER',cny_page='INTEGER',
                cas_page='INTEGER',status='VARCHAR'))
            nominate(c)
            _version_gates(c,reader,pins)
            c.execute(f"""CREATE TEMP TABLE approved_fy AS SELECT sid,part,term,pub,last_day,amt,route,witness
               FROM proofs WHERE route IN ('{DIRECT}','{LATER}');
               CREATE TEMP TABLE field_review AS WITH counts AS (SELECT y.*,
                 (SELECT count(*) FROM annual_pages p WHERE (p.sid,p.part,p.term)=(y.sid,y.part,y.term)) AS annual_reports,
                 (SELECT count(*) FROM annual_pages p WHERE (p.sid,p.part,p.term)=(y.sid,y.part,y.term)
                   AND p.status='located_signed_current') located,
                 (SELECT string_agg(DISTINCT p.status,'|' ORDER BY p.status) FROM annual_pages p
                   WHERE (p.sid,p.part,p.term)=(y.sid,y.part,y.term)) original_outcomes,
                 (SELECT string_agg(DISTINCT d.decision,'|' ORDER BY d.decision) FROM decisions d WHERE
                   (d.sid,d.part,d.term)=(y.sid,y.part,y.term) AND d.route IN ('{DIRECT}','{LATER}')) decision_outcomes,
                 (SELECT count(*) FROM approved_fy d WHERE (d.sid,d.part,d.term)=(y.sid,y.part,y.term)) approved_intervals,
                 (SELECT max(d.last_day) FROM approved_fy d WHERE (d.sid,d.part,d.term)=(y.sid,y.part,y.term)) last_supported
                 FROM years y) SELECT *,
                 CASE WHEN approved_intervals>0 THEN 'verified_field_intervals' WHEN decision_outcomes IS NOT NULL THEN decision_outcomes
                   WHEN located>0 THEN 'supplier_version_scope_or_dates_unresolved' ELSE original_outcomes END status
                 FROM counts""")
            specs={'approved_fy':'FROM approved_fy ORDER BY ALL','field_review':'FROM field_review ORDER BY ALL',
                   'originals':'FROM annual_pages ORDER BY ALL','nominations':'FROM structured_candidates ORDER BY ALL',
                   'decisions':f"FROM decisions WHERE route IN ('{DIRECT}','{LATER}') ORDER BY ALL"}
            paths={k:out/(k+'.parquet') for k in specs}
            for k,sql in specs.items():save(c,sql,paths[k])
            stats={k:c.execute('SELECT count(*) FROM ('+sql+')').fetchone()[0] for k,sql in specs.items()}
            stats.update(annual_documents=len(jobs),issuer_years=196,scope_keys=690)
            return paths,stats
    with exclusive_file_lock(settings.state/(NAME+'-profit.lock')):
        checkpoint(settings,reader,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')


if __name__=='__main__':
    import argparse
    from .config import load_settings
    parser=argparse.ArgumentParser();parser.add_argument('queue_path');parser.add_argument('queue_sha256')
    args=parser.parse_args()
    print(publish_profit(load_settings(),dict(path=args.queue_path,sha256=args.queue_sha256)))
