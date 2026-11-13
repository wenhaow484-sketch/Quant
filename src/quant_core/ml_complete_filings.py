"""All unresolved carrier reports. Directory and file receipts are separate, immutable recovery points."""
from calendar import monthrange
from collections import Counter,defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import date
from decimal import Decimal,InvalidOperation
from hashlib import sha256 as digest
from pathlib import Path
import re

import duckdb
import requests

from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .financial_disclosure import read_statements, compact, VALUES, LABELS
from .financial_filing_campaign import date_evidence, pdf_bytes
from .financial_repair_pages import issuer_proof, signature
from .lake import json_new,sha256,utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_queue import NAME, CONNECT, read, bind_ref
from .ml_complete_index import normalize, DIRECTORY
from .ml_complete_evidence import FIELD
from .ml_complete_print import multi_period_cells, correction_cells
from .ml_disclosure_queue import RELEASE as V8, V4, V6, V7
from .ml_coverage_queue import V5
from .ml_coverage_filings import earlier_basis
from .ml_disclosure_evidence import public_rows,FINANCIAL_CORE
from .published_experiments import PublicationReader
from .style_coverage_sources import bind
from .style_panel import save

FIELD_TERM={v:k for k,v in FIELD.items()}
INSTRUMENT=re.compile(r'^其他权益工具(?:合计)?$')
FINAL='https://static.cninfo.com.cn/finalpage/'


def quarter_end(q):
    if not q or not re.fullmatch(r'20\d{2}q[1-4]',q):
        return None
    y,m=int(q[:4]),int(q[-1])*3
    return date(y,m,monthrange(y,m)[1])


def catalog(settings,c,r,pins,partial):
    base=read(V8)
    # The only scratch files consumed during the optional online warm-up are immutable positive
    # page responses of this exact query plan; final acceptance uses the finished directory manifest.
    entries=[]
    if 'directory' in pins and not partial:
        d=r.json(r.json(pins['directory'])['outputs']['directory'])
        entries.extend(d['documents'])
    elif partial:
        index_root=settings.raw/'official_filings'/NAME/'directory'
        from . import ml_complete_index
        deps=dict(plan=pins['plan'],v8_offers=base['directory'],engine=sha256(Path(ml_complete_index.__file__)))
        folder=index_root/fingerprint(deps)/'pages'
        for p in sorted(folder.glob('*.json')):
            rec=read(p)
            if rec.get('request',{}).get('url')!=DIRECTORY or rec.get('error'):continue
            for row in rec['body'].get('announcements') or []:
                x=normalize(row)
                if x:
                    entries.append(dict(x,received_at=rec['received_at']))
    src=read(FINANCIAL_CORE)['core']
    for x in r.json(r.json(src)['dependencies']['evidence']['documents'])['files']:
        if x.get('file'):
            entries.append(dict(x,document=dict(path=x['file'],sha256=x['sha256'])))
    for x in r.json(r.json(base['filings'])['outputs']['filings'])['documents']+r.json(read(V7)['collection'])['documents']+r.json(read(V7)['basis'])['documents']:
        if x.get('document'):
            entries.append(x)
    for x in r.json(read(V5)['documents'])['documents']:
        if x.get('document'):
            entries.append(x)
    for ref in read(V6)['collection_passes']:
        for x in r.json(ref)['documents']:
            if x.get('url') and x.get('document'):
                entries.append(dict(x,symbol=x['security_id'],announced_on=x['pub'],kind='correction_notice',
                                    quarter=None,title=x.get('title','')))
    for x in r.json(r.json(base['directory'])['outputs']['directory'])['rows']:
        entries.append(dict(symbol=x['symbol'],quarter=None,kind='offering',title=x['title'],announced_on=x['pub'],
                            url=x['url'],offering=x['kind'],received_at=x.get('received_at')))
    # AEC contains an audited original number and official date for correction documents.
    history=r.json(read(V4)['history'])
    bind_ref(c,r,'events9',r.json(history['dependencies']['catalog'])['events'])
    corrections=c.sql("""SELECT DISTINCT n.stock_code,min(e.Title) title,e.event_day::DATE pub,e.AnnouncementID id,
        e.stated_period::DATE period FROM work n JOIN events9 e ON left(n.stock_code,6)=e.Symbol
        AND (e.stated_period=n.part OR e.stated_period IS NULL AND try_cast(e.CorrectionYear AS INT)=year(n.part))
        WHERE e.event_day::DATE<n.hi AND e.AnnouncementID SIMILAR TO '[0-9]+' GROUP BY 1,3,4,5""").fetchall()
    by_date=defaultdict(list)
    for item in entries:
        by_date[item['symbol'],item['announced_on']].append(item)
    for sym,title,pub,aid,part in corrections:
        # Some AEC numbers are internal CSMAR identifiers. Use the official directory's
        # independently matched title and day for these, never manufacture an HTTP path.
        hits=[x for x in by_date.get((sym,str(pub)),()) if x.get('announcement_id')==aid
              or compact(x.get('title',''))==compact(title or '')] if len(aid)!=10 else []
        if hits:
            entries.extend(dict(x,corrected_part=str(part) if part else None) for x in hits)
        elif len(aid)==10:
            entries.append(dict(symbol=sym,title=title or '',kind='correction_notice',quarter=None,
                corrected_part=str(part) if part else None,announced_on=str(pub),url=FINAL+str(pub)+'/'+aid+'.PDF',
                announcement_id=aid))
    dates=defaultdict(set);canonical={}
    for x in entries:
        if not x.get('url') or not date_evidence(x):continue
        if x.get('kind') not in ('report','corrected_report','correction_notice','offering','unassigned_correction') and x.get('offering') not in ('formal_issuance','published_prospectus_intent','financial_review_attachment'):continue
        # Summaries and English copies cannot replace a full domestic statement.
        if any(w in x.get('title','') for w in ('摘要','英文','报告正文')):continue
        key=(x['symbol'],x['announced_on'],x['url'])
        canon=canonical.setdefault(key,dict(x))
        if x.get('document'):
            canon['document']=x['document']
            if x.get('received_at'):canon['received_at']=x['received_at']
        if x.get('corrected_part'):
            dates[key].add(x['corrected_part'])
    rows=[];lookup={}
    for (symbol,day,url),x in canonical.items():
        k=fingerprint([symbol,day,url])
        lookup[k]=x
        carrier=quarter_end(x.get('quarter'))
        for part in dates.get((symbol,day,url)) or [None]:
            rows.append(dict(id=k,symbol=symbol,pub=day,carrier=carrier,correction=part,kind=x['kind'],
                             offer=bool(x.get('offering') or x['kind']=='offering'),cached=bool(x.get('document'))))
    public_rows(c,rows,'documents',dict(id='VARCHAR',symbol='VARCHAR',pub='DATE',carrier='DATE',correction='DATE',
                                        kind='VARCHAR',offer='BOOLEAN',cached='BOOLEAN'))
    return lookup


def tasks(c,r,pins):
    bind_ref(c,r,'q',r.json(pins['plan'])['outputs']['needs'])
    bind_ref(c,r,'local',r.json(pins['local'])['outputs']['proofs'])
    if 'local_panel' in pins:
        verified=r.json(pins['local_panel'])
        if verified['dependencies']['evidence']!=pins['local'] or verified['dependencies']['plan']!=pins['plan']:
            raise ValueError('Local checkpoint and work list differ')
        bind(c,'gap_audit',[r.file(r.json(m)['outputs']['gap_decisions']) for m in verified['months'].values()])
        # Only query carriers capable of changing a still missing row on the relevant dates.
        # Drop a proved term for that day, including disjoint valid intervals in the same year.
        c.execute("""CREATE TEMP TABLE pending AS SELECT q.* EXCLUDE(lo,hi,n,eligible),
            min(g.trade_date::DATE) lo,max(g.trade_date::DATE) hi,count(*) n,count_if(g.price_volume_valid) eligible
            FROM q JOIN gap_audit g ON g.stock_code=q.stock_code AND g.security_id=q.security_id
            AND g.mask=q.mask AND g.factor=q.factor AND g.trade_date::DATE BETWEEN q.lo AND q.hi
            AND (q.term='main_disclosure' AND g.trade_date::DATE=q.part
                 OR q.term<>'main_disclosure' AND g.report_period=q.report_period)
            WHERE g.disposition NOT IN ('recovered','formula_undefined')
            AND NOT EXISTS(SELECT 1 FROM local p WHERE p.sid=q.security_id AND p.part=q.part AND p.term=q.term
                AND p.template=q.kind AND p.pub<g.trade_date::DATE AND (p.last_day IS NULL OR g.trade_date::DATE<=p.last_day))
            GROUP BY ALL""")
    else:
        c.execute('CREATE TEMP VIEW pending AS FROM q')
    c.execute("""CREATE TEMP TABLE work AS SELECT stock_code,security_id,report_period,kind,term,part,min(lo) lo,max(hi) hi,
        sum(eligible) weight,sum(eligible) FILTER(WHERE bit_count(mask)=1) joint_weight FROM pending
        WHERE term<>'market_cap'
        GROUP BY 1,2,3,4,5,6""")
    c.execute("""DELETE FROM work w WHERE EXISTS(SELECT 1 FROM local p WHERE p.sid=w.security_id AND p.part=w.part
        AND p.template=w.kind AND p.term=w.term AND p.pub<w.lo AND (p.last_day IS NULL OR p.last_day>=w.hi))""")
    core=r.json(r.json(read(V5)['evidence'])['dependencies']['financial'])
    bind(c,'panda',[r.file(p['file']) for p in core['partitions']])
    c.execute("""CREATE TEMP TABLE batch AS SELECT DISTINCT p.stock_code,p.report_end::DATE part,p.announced_on::DATE pub
        FROM panda p WHERE EXISTS(SELECT 1 FROM work w WHERE w.stock_code=p.stock_code AND p.announced_on::DATE<w.hi
            AND (p.report_end::DATE=w.part OR w.term='main_disclosure' AND w.hi-p.report_end::DATE BETWEEN 0 AND 250))""")
    # Bind a prospectus lacking a printed stock code to the same issuer via the audited
    # issuer name on a dated CSMAR record, in addition to the official issuer/date directory.
    wide=r.json(r.json(r.json(read(V4)['history'])['dependencies']['catalog'])['dependencies']['wide'])
    bind(c,'names9',[r.file(p['parquet']) for p in wide['parts']['IAR_Rept'].values()])
    return c.sql('SELECT count(*) FROM work').fetchall()[0][0]


def target_rows(c):
    # Match actual report roles. Query main-clock requests through the full 250-day eligibility window.
    c.execute("""CREATE TEMP TABLE links AS SELECT DISTINCT d.id,w.stock_code,w.report_period,w.kind,w.term,w.part,
        w.lo,w.hi,w.weight,coalesce(w.joint_weight,0) joint_weight FROM work w JOIN documents d
        ON d.symbol=w.stock_code AND d.pub<w.hi AND (
          (d.carrier IS NOT NULL AND (d.carrier=w.part OR
             (d.carrier=last_day(w.part+INTERVAL '1 year') AND w.term IN('profit','parent_profit','ocf','revenue')) OR
             (year(d.carrier)=year(w.part)+1 AND month(w.part)=12 AND w.term IN('assets','liabilities','parent_equity','ordinary_book')) OR
             (w.term='main_disclosure' AND d.carrier BETWEEN w.lo-250 AND w.hi))) OR
          (d.correction=w.part OR d.correction IS NULL AND d.carrier IS NULL AND d.kind IN ('correction_notice','unassigned_correction')
             AND year(w.part) BETWEEN year(d.pub)-1 AND year(d.pub)) OR
          (d.offer AND EXISTS(SELECT 1 FROM batch p WHERE (p.stock_code,p.pub)=(w.stock_code,d.pub)
            AND (p.part=w.part OR w.term='main_disclosure' AND w.hi-p.part BETWEEN 0 AND 250))))
        WHERE d.pub>=coalesce(d.carrier,w.part-250)""")
    return c.sql("""SELECT id,max(joint_weight) joint,max(weight) weight,count(DISTINCT term) fields
        FROM links GROUP BY id ORDER BY joint DESC,weight DESC,fields DESC,id""").fetchall()


def inferred_book(doc,item,cells):
    """Only subtract explicitly printed nonordinary equity. A blank tool line is not zero."""
    parents=[x for x in cells if x['field']=='parent_equity' and x['column']=='current' and x['original_unit']=='元']
    out=[]
    for p in parents:
        page=p['pdf_page']-1
        lines=doc[page].get_text(sort=True).splitlines()
        if any('母公司资产负债表' in compact(l) for l in lines):continue
        amounts={}
        # Locate the current column by the unique signed parent-equity value on this page.
        columns=set()
        for line in lines:
            hit=VALUES.search(line)
            if hit and re.fullmatch(LABELS['parent_equity'],compact(line[:hit.start()])):
                raw=hit[1].split()
                if len(raw)==2:
                    columns.update(i for i,val in enumerate(raw) if
                        Decimal(val.replace(',','').replace('(','-').replace(')',''))==Decimal(str(p['amount_cny'])))
        if len(columns)!=1:continue
        col,=columns
        for line in lines:
            hit=VALUES.search(line)
            if not hit:continue
            label=compact(line[:hit.start()])
            raw=hit[1].split()
            if INSTRUMENT.fullmatch(label) and len(raw)==2:
                amounts.setdefault('tools',set()).add(Decimal(raw[col].replace(',','').replace('(','-').replace(')','')))
        if len(amounts.get('tools',()))==1:
            tool=next(iter(amounts['tools']))
            if tool>=0:
                out.append(dict(p,field='ordinary_book',amount_cny=float(Decimal(str(p['amount_cny']))-tool)))
    return out


def extract_report(doc,item,prior,*,diagnostics=None):
    valid=issuer_proof(doc,item,True)
    if not valid and (item.get('offering') in ('formal_issuance','published_prospectus_intent') or item.get('kind')=='offering'):
        names,codes=signature(doc)
        if not codes and len(names)==1 and date_evidence(item):
            name=names[0]
            # Every extracted company name must also appear as the issuer in the signed prospectus itself.
            signed=False
            for page in doc:
                section=compact(page.get_text(sort=True))
                if (re.search(r'发行人(?:中文名称|全称|名称)?[:：]?'+re.escape(name),section)
                    or re.search(r'(?:中文名称|公司名称)[:：]?'+re.escape(name)+r'(?:英文名称|公司英文名称|英文名|注册资本)',section)
                    and any(v in section for v in ('发行人','公司概况','基本情况'))):
                    signed=True
                    break
            if name in compact(item.get('title','')) or signed and item.get('short_name') and item['short_name'] in name:
                valid='dated_issuer_directory_and_named_prospectus'
    if not valid:return [],'issuer_not_verified',False
    if not item.get('quarter') or item['kind'] not in ('report','corrected_report'):
        rows=multi_period_cells(doc,FIELD_TERM)
        if item['kind'] in ('correction_notice','unassigned_correction'):
            rows+=correction_cells(doc,FIELD_TERM)
        return rows,'located_fields' if rows else 'nonperiodic_period_scope_or_amount_unresolved',False
    diag={} if diagnostics is None else diagnostics
    cells=read_statements(doc,item,core_fields=tuple(FIELD_TERM),diagnostics=diag)
    earlier=[(day,ref) for day,ref in prior.get(item['symbol'],()) if day<item['announced_on']]
    backed=max(earlier,default=None) if diag['domestic_quarter_template'] and not diag['alternative_basis'] else None
    selected=[]
    for p in cells+inferred_book(doc,item,cells):
        if p['field'] not in FIELD_TERM and p['field']!='ordinary_book':continue
        if (diag['alternative_basis'] or p['scope']!='consolidated' or
            p['currency_confirmation']!='explicit' and not backed or p['basis_confirmation']!='explicit' and not backed):continue
        selected.append(dict(part=str(quarter_end(p['report_period'])),term=FIELD_TERM.get(p['field'],'ordinary_book'),
            amt=str(p['amount_cny']),page=p['pdf_page'],unit=p['original_unit'],side=p['column'],
            scope='consolidated',period_basis=p['period_basis'],
            basis='printed' if p['basis_confirmation']=='explicit' and p['currency_confirmation']=='explicit' else backed[1]))
    basis=bool(item['quarter'].endswith(('q4','q2')) and diag['explicit_cas'] and not diag['alternative_basis']
        and any(v['currency_confirmation']=='explicit' and v['column']=='current' for v in cells))
    return selected,'located_fields' if selected else 'period_scope_unit_or_amount_unresolved',basis


def parse_file(path,item,priors,alternate=False):
    import fitz
    fitz.TOOLS.mupdf_display_errors(False)
    fitz.TOOLS.mupdf_display_warnings(False)
    fitz.TOOLS.mupdf_warnings()
    with fitz.open(path) as doc:
        diagnostics={}
        cells,status,basis=extract_report(doc,item,{item['symbol']:priors},diagnostics=diagnostics)
        if alternate and item.get('quarter') and item['kind'] in ('report','corrected_report'):
            from .ml_complete_layouts import alternate_cells
            from .ml_complete_field_repairs import verify_printed_cells
            from .ml_complete_audited_columns import audited_statement_cells
            end=quarter_end(item['quarter'])
            rejected=[]
            prior=max(((day,ref) for day,ref in priors if day<item['announced_on']),default=None)
            if cells:
                cells,rejected=verify_printed_cells(doc,cells,end,repair_swapped_columns=True)
            if status=='period_scope_unit_or_amount_unresolved' or rejected:
                extra=alternate_cells(doc,end,FIELD_TERM,prior_basis=prior[1] if prior else None,item=item)
                special=[v for v in extra if v['basis']=='explicit_group_columns']
                checked,_=verify_printed_cells(doc,[v for v in extra if v not in special],end)
                cells.extend(special+checked)
            if diagnostics and not diagnostics['alternative_basis']:
                # This parser requires an explicit CNY unit on the same table. For a
                # statutory quarter, an earlier issuer-specific CAS witness can supply the basis.
                basis_ref='current_cas' if diagnostics['explicit_cas'] else (
                    prior[1] if prior and diagnostics['domestic_quarter_template'] else None)
                if basis_ref:
                    cells.extend(audited_statement_cells(doc,end,basis=basis_ref,allow_revenue=True))
            if cells:status='located_fields'
            elif rejected:status='ambiguous_scope_or_column_on_page'
        warnings=fitz.TOOLS.mupdf_warnings()
        if re.search('cannot find object in xref|cannot find startxref|broken document',warnings,re.I):
            return [],'incomplete_pdf_objects',False
        return cells,status,basis


def process_pdf(settings,r,item,cache,prior,parser,alternate=False,*,cache_only=False):
    key=fingerprint([item['symbol'],item['announced_on'],item['url']])
    stored=cache/'receipts'/key[:2]/(key+'.json')
    if stored.exists():
        rec=read(stored)
        if not rec.get('error'):
            r.file(rec['document'])
        return rec
    stored.parent.mkdir(parents=True,exist_ok=True)
    counts=Counter();reference=item.get('document')
    rec=dict(sid=item['symbol'],pub=item['announced_on'],url=item['url'],carrier=item.get('quarter'),
             kind=item['kind'],received=item.get('received_at'),cells=[])
    try:
        binary_store=cache.parents[1]/'pdf_by_url'/key[:2]
        manifest=binary_store/(key+'.json')
        if reference is None and manifest.exists():
            saved=read(manifest)
            if saved['url']!=item['url']:raise ValueError('pdf url mismatch')
            reference=saved['document'];rec['received']=saved['received']
        if reference is None:
            # Before the URL store existed, the same originals were referenced by parser-specific receipts.
            for older in cache.parent.glob('*/receipts/'+key[:2]+'/'+key+'.json'):
                old=read(older)
                if old.get('document') and (old['sid'],old['pub'],old['url'])==(item['symbol'],item['announced_on'],item['url']):
                    reference=old['document'];rec['received']=old.get('received')
                    break
        if reference is None and cache_only:
            return None
        if reference is None:
            data,final=pdf_bytes(item['url'],counts,cache)
            if not data.startswith(b'%PDF-'):
                raise ValueError('not_pdf')
            path=binary_store/(key+'.pdf');path.parent.mkdir(parents=True,exist_ok=True)
            if path.exists() and digest(data).hexdigest()!=sha256(path):
                path=binary_store/(key+'-'+digest(data).hexdigest()+'.pdf')
            if not path.exists():
                temp=binary_store/(key+'.download')
                with temp.open('wb') as f:f.write(data)
                temp.replace(path)
            reference=file_reference(settings,path)
            rec.update(received=utc_now(),final_url=final)
            json_new(manifest,dict(url=item['url'],received=rec['received'],document=reference,
                requests=counts['requests'],bytes=counts['response_bytes']))
        path=r.file(reference)
        cells,status,basis=parser.submit(parse_file,path,dict(item,sha256=reference['sha256']),prior[item['symbol']],alternate).result()
        rec.update(document=reference,cells=cells,status=status,explicit_basis=basis)
    except (PermissionError,ValueError,RuntimeError,requests.RequestException,InvalidOperation) as exc:
        rec.update(error=type(exc).__name__+':'+str(exc)[:100] if isinstance(exc,(ValueError,PermissionError)) else type(exc).__name__,
                   document=reference,status='source_unavailable' if reference is None else 'unreadable_layout')
    rec['requests']=counts['requests'];rec['bytes']=counts['response_bytes']
    json_new(stored,rec)
    return rec


def filings(settings,pins,*,partial=False,supplement=False,cache_only=False):
    r=PublicationReader(settings)
    if not supplement and not partial and 'regular_directory' in pins:
        pins={**pins,'directory':pins['regular_directory']}
    deps=dict(plan=pins['plan'],local=pins['local'],engine=sha256(Path(__file__)),
              parser=sha256(Path(__file__).with_name('financial_disclosure.py')),
              annex=sha256(Path(__file__).with_name('ml_complete_print.py')),v8=read(V8)['filings'])
    import fitz
    deps['pymupdf']=fitz.VersionBind
    if supplement:
        deps['layouts']=sha256(Path(__file__).with_name('ml_complete_layouts.py'))
        deps['physical_cells']=sha256(Path(__file__).with_name('ml_complete_field_repairs.py'))
        deps['audited_columns']=sha256(Path(__file__).with_name('ml_complete_audited_columns.py'))
        deps['repair_directory']=sha256(Path(__file__).with_name('ml_complete_repair_sources.py'))
        deps['old_value_targets']=pins['old_value_targets']
    if 'local_panel' in pins: deps['local_panel']=pins['local_panel']
    cache=settings.raw/'official_filings'/NAME/'documents'/fingerprint(deps)
    cache.mkdir(parents=True,exist_ok=True)
    priors=defaultdict(list)
    for sym,d,ref in earlier_basis(r):priors[sym].append((d,ref))
    if not partial:deps['directory']=pins['directory']
    if supplement and not cache_only and pins.get('filings_base'):
        deps['prior_filings']=pins['filings_base']
    root=settings.reports/NAME/'filings'/fingerprint(deps)
    def produce(out=None):
        with duckdb.connect(config=CONNECT) as c:
            n=tasks(c,r,pins);items=catalog(settings,c,r,pins,partial)
            names=dict(c.sql("""SELECT Stkcd,min(Stknme) FROM names9 WHERE nullif(Stknme,'') IS NOT NULL
                GROUP BY Stkcd HAVING count(DISTINCT Stknme)=1""").fetchall())
            for item in items.values():item['short_name']=names.get(item['symbol'][:6])
            ranking=target_rows(c)
            if supplement:
                from .ml_complete_repair_sources import add_repair_links
                ranking=add_repair_links(c,items,r.json(pins['old_value_targets']))
                # Project every original through the final scope/column checks, including
                # first-pass successes. The URL store supplies all previously acquired PDFs.
            # The same PDF may have repeated directory entries. Cache by verified issuer/day/URL.
            print(f'Documents to examine: {len(ranking)}. Remaining field groups: {n}.',flush=True)
            # Annual and half-year statements already in the work list can serve as earlier
            # domestic-basis witnesses for this issuer. Dates and hashes are retained.
            # Download/extract once in chronological order by issuer before evaluating its quarters.
            dated_issuers=defaultdict(list)
            for rank in ranking:
                item=items[rank[0]]
                dated_issuers[item['symbol']].append(rank)
            if cache_only:
                blobs=cache.parents[1]/'pdf_by_url'
                ready={p.stem for p in blobs.glob('*/*.json')}
                dated_issuers={sym:entries for sym,entries in dated_issuers.items() if all(
                    e[0] in ready or items[e[0]].get('document') for e in entries)}
                print('Offline recheck on complete cached issuer packages:',
                      sum(map(len,dated_issuers.values())),'documents.',flush=True)
            elif supplement:
                # One network queue and one host throttle. Start outstanding acquisitions
                # while other parser workers read fully cached issuers. Within each group
                # retain priority by expected recoveries; never change an issuer's date order.
                from itertools import zip_longest
                ready={p.stem for p in (cache.parents[1]/'pdf_by_url').glob('*/*.json')}
                cached,missing=[],[]
                for sym,entries in dated_issuers.items():
                    group=cached if all(e[0] in ready or items[e[0]].get('document') for e in entries) else missing
                    group.append((sym,entries))
                dated_issuers=dict(pair for batch in zip_longest(missing,cached) for pair in batch if pair)
            paths={}
            if out:
                paths['links']=out/'links.parquet';save(c,'FROM links ORDER BY id,part,term',paths['links'])
            rows=[];traces=[];meter=Counter()
            def job(entries):
                issuer_rows=[]
                for entry in sorted(entries,key=lambda e:(items[e[0]]['announced_on'],e[0])):
                    doc_id=entry[0];item=items[doc_id]
                    receipt=process_pdf(settings,r,item,cache,priors,parser,supplement,cache_only=cache_only)
                    if receipt is None:raise ValueError('Cached issuer package lost a source')
                    if receipt.get('explicit_basis'):
                        priors[item['symbol']].append((receipt['pub'],receipt['document']['sha256']))
                    issuer_rows.append((doc_id,receipt))
                return issuer_rows
            from itertools import chain
            # MuPDF documents must not be read concurrently by threads in the same process.
            # Download threads share the existing per-host throttler; each parser has its own process.
            parser_workers=6 if supplement else 3
            with ProcessPoolExecutor(max_workers=parser_workers) as parser, ThreadPoolExecutor(max_workers=parser_workers+1) as pool:
                for i,(did,rec) in enumerate(chain.from_iterable(pool.map(job,dated_issuers.values()))):
                    meter.update({rec['status']:1,'requests':rec['requests'],'bytes':rec['bytes']})
                    if (i+1)%200==0:print(f'Examined {i+1}/{len(ranking)}',flush=True)
                    if not out:continue
                    traces.append(dict(id=did,sid=rec['sid'],pub=rec['pub'],status=rec['status'],error=rec.get('error'),
                        url=rec['url'],sha=(rec.get('document') or {}).get('sha256'),cells=len(rec['cells'])))
                    for v in rec['cells']:
                        rows.append(dict(sid=rec['sid'],part=v['part'],term=v['term'],pub=rec['pub'],amt=v['amt'],
                            carrier=v.get('carrier_period') or str(quarter_end(rec['carrier'])),
                            route='printed_'+str(v['side']),witness=('|'.join((rec['document']['sha256']+'@'+str(v['page']),
                                v['unit'],v['scope'],v['period_basis'],v.get('basis','explicit')))),
                            received=rec.get('received'),doc_id=did))
            if not out:return dict(meter,documents=len(ranking))
            public_rows(c,rows,'printed',{'sid':'VARCHAR','part':'DATE','term':'VARCHAR','pub':'DATE','amt':'DECIMAL(32,2)',
                'carrier':'DATE','route':'VARCHAR','witness':'VARCHAR','received':'VARCHAR','doc_id':'VARCHAR'})
            from .ml_finance_periods import classify
            classify(c,r,r.json(read(V4)['history'])['dependencies']['catalog'])
            c.execute("""CREATE TEMP TABLE cells AS SELECT p.*,coalesce(t.kind,'general_only') AS template,t.entity
                FROM printed p LEFT JOIN templates t ON t.symbol=left(p.sid,6) AND t.period=p.carrier
                LEFT JOIN templates prev ON prev.symbol=left(p.sid,6) AND prev.period=p.part
                WHERE (t.kind IS NULL AND prev.kind IS NULL OR t.kind=prev.kind AND t.entity=prev.entity)
                  AND (t.kind IS NULL OR t.kind<>'ambiguous' AND t.entity IS NOT NULL)
                  AND NOT (p.term='revenue' AND t.kind IS NOT NULL)""")
            public_rows(c,traces,'traces',dict(id='VARCHAR',sid='VARCHAR',pub='DATE',status='VARCHAR',error='VARCHAR',url='VARCHAR',sha='VARCHAR',cells='BIGINT'))
            if c.execute('SELECT count(*) FROM (SELECT DISTINCT id FROM links EXCEPT SELECT id FROM traces)').fetchone()[0]:
                raise ValueError('Unexamined target document')
            if c.execute('SELECT count(*)-count(DISTINCT id) FROM traces').fetchone()[0]:
                raise ValueError('Duplicate filing outcome in final directory')
            for t in ('cells','traces'):
                paths[t]=out/(t+'.parquet');save(c,'FROM '+t+' ORDER BY ALL',paths[t])
            return paths,dict(meter,documents=c.execute('SELECT count(*) FROM traces').fetchone()[0],
                newly_examined=len(ranking),remaining_field_groups=n)
    lock=NAME+('-offline-column-check.lock' if cache_only else '-documents.lock')
    with exclusive_file_lock(settings.state/lock):
        if partial or cache_only:return produce()
        checkpoint(settings,r,root,deps,produce)
    return file_reference(settings,root/'manifest.json')
