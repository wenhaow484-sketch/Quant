"""Only consult underlying filings for unresolved V8 amount/date combinations."""
from collections import Counter
from datetime import date
from calendar import monthrange
from pathlib import Path
from hashlib import sha256 as digest
import re
import time

import duckdb
import requests

from .bulk_month import fingerprint
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .financial_disclosure import read_statements
from .financial_filing_campaign import classify_title, date_evidence, pdf_bytes
from .financial_publication_index import official_copies
from .financial_repair_pages import issuer_proof
from .lake import json_new, sha256, utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_coverage_filings import earlier_basis
from .ml_disclosure_evidence import FINANCIAL_CORE
from .ml_disclosure_queue import CONNECT, NAME, TERMS, V4, V7, bind_ref
from .published_experiments import PublicationReader
from .style_coverage_sources import TERMS as FIELD_MAP


def period_end(q):
    y,m=int(q[:4]),3*int(q[-1])
    return date(y,m,monthrange(y,m)[1])


def filing_targets(c,r,pins):
    bind_ref(c,r,'q',r.json(pins['plan'])['outputs']['queue'])
    audit=r.json(pins['supplier_review'])
    bind_ref(c,r,'pr',audit['outputs']['proofs'])
    bind_ref(c,r,'dates',r.json(read(V4)['history'])['outputs']['dates'])
    # A written closing balance can be in the original statement or the explicit 31 December
    # column of a later report. The latter must never be inferred from a labelled opening balance.
    return c.sql("""WITH slots AS (
        SELECT q.*,d.period carrier,d.pub FROM q JOIN dates d ON d.symbol=left(q.security_id,6)
        AND (d.period=q.part OR (q.term IN ('profit','parent_profit') AND d.period=last_day(q.part+INTERVAL '1 year'))
          OR (q.term IN ('assets','parent_equity') AND month(q.part)=12 AND year(d.period)=year(q.part)+1))
        WHERE d.pub<q.hi AND q.kind='general_only' AND q.eligible>0 AND NOT EXISTS (
          SELECT 1 FROM pr p WHERE (p.security_id,p.part,p.term)=(q.security_id,q.part,q.term) AND p.pub<=greatest(d.pub,q.lo-1)
          AND (p.last_signal_day IS NULL OR p.last_signal_day>=q.hi)))
        SELECT security_id,carrier,pub,count(DISTINCT term) fields,sum(eligible)::BIGINT dependency_days
        FROM slots GROUP BY 1,2,3 ORDER BY 4 DESC,5 DESC,1,2""").fetchall()


def collect_filings(settings,pins):
    r=PublicationReader(settings)
    prior=read(V7)
    archive=r.json(read(FINANCIAL_CORE)['core'])['dependencies']['evidence']['documents']
    deps=dict(review=pins['supplier_review'],queue=pins['plan'],archive=archive,prior=prior['collection'],
              basis=prior['basis'],engine=sha256(Path(__file__)))
    root=settings.raw/'official_filings'/NAME/'filings'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config=CONNECT) as c:
            targets=filing_targets(c,r,pins)
        cached={}
        for x in r.json(archive)['files']:
            if x.get('file') and x.get('kind')=='report' and date_evidence(x) and not any(t in x['title'] for t in ('英文','摘要','正文')):
                cached.setdefault((x['symbol'],x['quarter'],x['announced_on']),{})[x['sha256']]=dict(x,
                    document={'path':x['file'],'sha256':x['sha256']},received_at=x.get('received_at'),origin='archive')
        for src in ('collection','basis'):
            for x in r.json(prior[src])['documents']:
                if x.get('document') and date_evidence(x):
                    cached.setdefault((x['symbol'],x['quarter'],x['announced_on']),{})[x['document']['sha256']]=dict(x,origin='v7_archive')
        entries=[]; metrics=Counter(); remote=[]
        for sid,part,day,n,impact in targets:
            key=(sid,f'{part.year}q{part.month//3}',str(day))
            hits=cached.get(key,{})
            if len(hits)==1:
                entry=next(iter(hits.values()))
                r.file(entry['document'])
                entries.append(entry)
            elif not hits and len(remote)<24:
                remote.append(key)
        for sid,q,pub in remote:
            folder=root/sid/(q+'_'+pub)
            folder.mkdir(parents=True,exist_ok=True)
            item=dict(symbol=sid,quarter=q,announced_on=pub,kind='report')
            receipt=folder/'receipt.json'
            if receipt.exists():
                x=read(receipt)
                if x.get('document'):
                    r.file(x['document'])
                entries.append(x)
                continue
            title=q[:4]+'年'+{'1':'第一季度报告','2':'半年度报告','3':'第三季度报告','4':'年度报告'}[q[-1]]
            try:
                found=official_copies(sid,[dict(item,title=title,announcement_id='v8')],dict(disclosure_from=pub,
                        disclosure_to=pub),folder,metrics,classify_title,read)
                matches=[x for path in folder.glob('*_periodic.json') for x in read(path) if x['quarter']==q
                         and x['announced_on']==pub and x['kind'] in ('report','corrected_report')]
                if len(matches)!=1 or matches[0]['kind']!='report' or found.get('v8',{}).get('url')!=matches[0]['url']:
                    raise ValueError('no_unique_report')
                url=matches[0]['url']
                if not date_evidence(dict(item,url=url)):
                    raise ValueError('unverified_storage_date')
                data,_=pdf_bytes(url,metrics,folder)
                path=folder/(digest(data).hexdigest()+'.pdf')
                if not path.exists():
                    with path.open('xb') as f:
                        f.write(data)
                entry=dict(item,url=url,title=matches[0]['title'],document=file_reference(settings,path),origin='targeted',received_at=utc_now())
                json_new(receipt,entry)
            except (ValueError,PermissionError,requests.RequestException) as exc:
                entry=dict(item,status=type(exc).__name__ if not isinstance(exc,ValueError) else 'unconfirmed_document_or_header')
            entries.append(entry)
        path=out/'filings.json'
        json_new(path,dict(documents=entries,targets=len(targets),remote_targeted=len(remote),requests=dict(metrics)))
        return {'filings':path},dict(targets=len(targets),cache_hits=len(entries)-len(remote),selected_remote=len(remote),
            documents=sum(bool(x.get('document')) for x in entries),**metrics)
    with exclusive_file_lock(settings.state/(NAME+'-filings.lock')):
        checkpoint(settings,r,root,deps,produce)
    return file_reference(settings,root/'manifest.json')


def extract(settings,pins):
    import fitz
    r=PublicationReader(settings)
    deps=dict(filings=pins['filings'],review=pins['supplier_review'],engine=sha256(Path(__file__)),
              parser=sha256(Path(__file__).with_name('financial_disclosure.py')),pdf=fitz.VersionBind,
              basis_core=read(FINANCIAL_CORE)['core'])
    root=settings.reports/NAME/'printed_cells'/fingerprint(deps)
    def produce(out):
        records=[];checks=[];prior=earlier_basis(r)
        reverse={FIELD_MAP[t][0]:t for t in TERMS}
        for x in sorted(r.json(r.json(pins['filings'])['outputs']['filings'])['documents'],
                        key=lambda d:(d['symbol'],d['announced_on'])):
            if not x.get('document'):
                checks.append(dict(symbol=x['symbol'],status=x['status']));continue
            reference=x['document']
            with fitz.open(r.file(reference)) as doc:
                item=dict(x,sha256=reference['sha256'])
                if not issuer_proof(doc,item,True):
                    checks.append(dict(symbol=x['symbol'],doc=reference['sha256'],status='unconfirmed_issuer'));continue
                diag={}
                cells=read_statements(doc,item,core_fields=tuple(reverse),diagnostics=diag)
            if diag['explicit_cas'] and any(v['currency_confirmation']=='explicit' for v in cells) and not diag['alternative_basis']:
                prior.append((x['symbol'],x['announced_on'],reference['sha256']))
            previous=max(((d,h) for s,d,h in prior if s==x['symbol'] and d<x['announced_on']),default=None)
            backed=bool(previous and diag['domestic_quarter_template'] and not diag['alternative_basis'])
            accepted=0
            for v in cells:
                if (v['field'] not in reverse or v['scope']!='consolidated' or diag['alternative_basis'] or
                    (v['currency_confirmation']!='explicit' or v['basis_confirmation']!='explicit') and not backed
                    or v['original_unit']!='元'):
                    continue
                # The parser only emits comparative balances with explicit 31 December labels.
                records.append(dict(symbol=x['symbol'],part=str(period_end(v['report_period'])),term=reverse[v['field']],
                    pub=x['announced_on'],amt=str(v['amount_cny']),route='target_original_'+v['column'],
                    witness=reference['sha256']+'@'+str(v['pdf_page'])+'|'+(previous[1] if backed else 'printed'),
                    received=x.get('received_at'),carrier=x['quarter'],url=x['url']))
                accepted+=1
            checks.append(dict(symbol=x['symbol'],doc=reference['sha256'],period=x['quarter'],cells=accepted,
                               status='extracted' if accepted else 'period_unit_or_scope_unconfirmed'))
        path=out/'cells.json'
        json_new(path,dict(rows=records,checks=checks))
        return {'cells':path},dict(documents=len(checks),fields=len(records),documents_with_cells=sum(bool(v.get('cells')) for v in checks))
    with exclusive_file_lock(settings.state/(NAME+'-extract.lock')):
        checkpoint(settings,r,root,deps,produce)
    return file_reference(settings,root/'manifest.json')
