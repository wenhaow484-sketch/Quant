"""从原缺口清单选择比较列载体；缓存优先，新增公告和同代码市值复查均有明确范围。"""
from collections import Counter
from hashlib import sha256 as digest
from pathlib import Path

import duckdb
import requests

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .financial_disclosure import read_statements
from .financial_filing_campaign import classify_title, date_evidence, pdf_bytes
from .financial_filing_subjects import signature
from .financial_publication_index import official_copies
from .lake import json_new, sha256, utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_coverage_queue import NAME, V4, bind_ref
from .reference_data import collect
from .replay_inputs import FrozenReader
from .style_cap_sources import request
from .style_coverage_sources import TERMS

FIELDS = tuple(x[0] for x in TERMS.values())


def ranked_reports(settings,reader,plan):
    old=reader.json(read(PROJECT_ROOT/'config/financial_release_v2.json')['core'])
    inventory=reader.json(old['dependencies']['evidence']['documents'])['files']
    archive={}
    for x in inventory:
        if (x.get('file') and x.get('kind')=='report' and date_evidence(x)
            and not any(tag in x['title'] for tag in ('摘要','正文','英文'))):
            archive.setdefault((x['symbol'],x['quarter'],x['announced_on']),[]).append(x)
    with duckdb.connect() as c:
        outputs=reader.json(plan)['outputs']
        bind_ref(c,reader,'q',outputs['carrier_fields'])
        bind_ref(c,reader,'lookup',reader.json(read(V4)['history'])['outputs']['lookup_audit'])
        bind_ref(c,reader,'needs',outputs['queue'])
        rows=c.sql("""SELECT q.security_id,q.report_period,q.first_disclosure,
            count(DISTINCT q.term) terms,max(q.eligible) eligible_days FROM q JOIN lookup l USING(security_id,part,term)
            WHERE q.security_id=q.stock_code AND q.eligible>0 AND NOT l.raw_present
            GROUP BY ALL ORDER BY terms DESC,eligible_days DESC,q.security_id,q.report_period""").fetchall()
        caps=c.sql("""SELECT stock_code,min(part)::VARCHAR,max(part)::VARCHAR FROM needs
            WHERE term='market_cap' GROUP BY stock_code ORDER BY 1""").fetchall()
    cached=[]; remote=[]
    for symbol,period,pub,terms,days in rows:
        quarter=f'{period.year}q{(period.month+2)//3}'
        key=(symbol,quarter,str(pub))
        hits=archive.get(key,[])
        if len(hits)>1:
            continue
        candidates=cached if hits else remote
        if len(candidates)<8:
            candidates.append((key,hits[0] if hits else None,terms,days))
        if len(cached)==len(remote)==8:
            break
    return cached+remote,caps


def earlier_basis(reader):
    from .ml_profit_evidence import RELEASE as V5
    core=reader.json(reader.json(read(V5)['evidence'])['dependencies']['financial'])
    with duckdb.connect() as con:
        bind_ref(con,reader,'cells',core['independent_checks'])
        rows=con.sql("""SELECT DISTINCT stock_code,disclosure_date::DATE,document_sha256 FROM cells
            WHERE scope='consolidated' AND currency='CNY' AND accounting_standard='PRC_CAS'
            AND basis_confirmation='explicit' AND currency_confirmation='explicit' AND "column"='current'
            AND issuer_check IN ('labelled_stock_code','prior_confirmed_cover_name')
            AND reason IN ('matched','official_filing_without_supplier_row') AND NOT coalesce(independent_conflict,false)
            AND nullif(evidence_issue,'') IS NULL ORDER BY 1,2,3""").fetchall()
    return [(s,str(d),h) for s,d,h in rows]


def collect_targets(settings,plan,*,basis_for=None):
    r=FrozenReader(settings)
    targets,caps=ranked_reports(settings,r,plan)
    if basis_for:
        targets=[]; caps=[]
        prior=earlier_basis(r)
        with duckdb.connect() as con:
            bind_ref(con,r,'dates',r.json(read(V4)['history'])['outputs']['dates'])
            for x in r.json(basis_for)['documents']:
                sid,day=x['symbol'],x['announced_on']
                if 'document' not in x or any(s==sid and d<day for s,d,_ in prior):
                    continue
                dates=con.execute("""SELECT period,pub FROM dates WHERE symbol=? AND pub<?::DATE
                    AND month(period) IN (6,12) ORDER BY pub DESC,period DESC LIMIT 1""",[sid[:6],day]).fetchall()
                if dates:
                    p,d=dates[0]
                    targets.append(((sid,f'{p.year}q{p.month//3}',str(d)),None,0,0))
    root=settings.raw/'official_filings'/NAME
    root.mkdir(parents=True,exist_ok=True)
    entries=[]; metrics=Counter()
    with exclusive_file_lock(root/'acquire.lock'):
        for (symbol,q,day),cached,terms,days in targets:
            item=dict(symbol=symbol,quarter=q,announced_on=day,kind='report')
            folder=root/symbol/(q+'_'+day)
            folder.mkdir(parents=True,exist_ok=True)
            receipt=folder/'receipt.json'
            if receipt.is_file():
                entry=read(receipt)
                if any(entry[k]!=v for k,v in item.items()):
                    raise ValueError('filing receipt no longer matches its issuer/period/date')
            elif cached:
                entry=dict(**item,url=cached['url'],document=dict(path=cached['file'],sha256=cached['sha256']),
                           received_at=cached.get('received_at'),source='prior_archive')
                json_new(receipt,entry)
            else:
                title=q[:4]+'年'+{'1':'第一季度报告','2':'半年度报告','3':'第三季度报告','4':'年度报告'}[q[-1]]
                try:
                    found=official_copies(symbol,[dict(item,title=title,announcement_id='target')],
                        dict(disclosure_from=day,disclosure_to=day),folder,metrics,classify_title,read)
                    matches=[v for p in folder.glob('*_periodic.json') for v in read(p)
                             if v['quarter']==q and v['announced_on']==day and v['kind'] in ('report','corrected_report')]
                    if len(matches)!=1 or matches[0]['kind']!='report' or 'target' not in found:
                        entries.append(dict(**item,status='no_unique_periodic_report'))
                        continue
                    url=found['target']['url']
                    if matches[0]['url']!=url or not date_evidence(dict(item,url=url)):
                        raise ValueError('official PDF issuer date mismatch')
                    content,final=pdf_bytes(url,metrics,folder)
                except (requests.RequestException, PermissionError) as exc:
                    entries.append(dict(**item,status=type(exc).__name__))
                    continue
                path=folder/(digest(content).hexdigest()+'.pdf')
                if not path.exists():
                    with path.open('xb') as dest:
                        dest.write(content)
                entry=dict(**item,url=final,document=file_reference(settings,path),received_at=utc_now(),source='targeted_report')
                json_new(receipt,entry)
            r.file(entry['document'])
            entries.append(dict(entry,requested_fields=terms,carrier_eligible_upper=days))
        tasks=[request('v7_zero_'+symbol,[symbol],lo,hi) for symbol,lo,hi in caps]
        receipt=file_reference(settings,collect(settings,tasks,max_attempts=2)) if tasks else None
        payload=dict(plan=plan,documents=entries,market=receipt,requests=dict(metrics))
        if basis_for:
            payload['basis_for']=basis_for
        path=root/('collection-'+fingerprint(payload)+'.json')
        if not path.exists():
            json_new(path,payload)
    return file_reference(settings,path)


def extract_cells(settings,collection,basis):
    import fitz

    r=FrozenReader(settings)
    src=r.json(collection)
    if r.json(basis)['basis_for']!=collection:
        raise ValueError('basis documents belong to a different collection')
    deps=dict(collection=collection,basis=basis,engine=sha256(Path(__file__)),parser=sha256(Path(__file__).with_name('financial_disclosure.py')),
              issuer=sha256(Path(__file__).with_name('financial_filing_subjects.py')),pdf=fitz.VersionBind)
    out=settings.reports/NAME/'cells'/fingerprint(deps)/'cells.json'
    with exclusive_file_lock(settings.state/'ml-coverage-v7-cells.lock'):
        if not out.is_file():
            rows=[]; checks=[]; prior=earlier_basis(r)
            for item in r.json(basis)['documents']+src['documents']:
                if 'document' not in item:
                    checks.append(dict(symbol=item['symbol'],status=item['status']))
                    continue
                with fitz.open(r.file(item['document'])) as doc:
                    _,codes=signature(doc)
                    if sorted(set(codes))!=[item['symbol'][:6]]:
                        checks.append(dict(symbol=item['symbol'],status='unconfirmed_issuer'))
                        continue
                    diag={}
                    cells=read_statements(doc,dict(item,sha256=item['document']['sha256']),core_fields=FIELDS,diagnostics=diag)
                    if diag['explicit_cas'] and any(x['currency_confirmation']=='explicit' for x in cells) and not diag['alternative_basis']:
                        prior.append((item['symbol'],item['announced_on'],item['document']['sha256']))
                    previous=max(((d,h) for sid,d,h in prior if sid==item['symbol'] and d<item['announced_on']),default=None)
                    backed=bool(previous and diag['domestic_quarter_template'] and not diag['alternative_basis'])
                    good=[x for x in cells if (x['currency_confirmation']=='explicit' or backed)
                          and (x['basis_confirmation']=='explicit' or backed)
                          and x['scope']=='consolidated' and not diag['alternative_basis']
                          and x['original_unit']=='元' and (x['column']=='current' or x['period_basis']=='ytd')]
                    rows.extend(dict(x,received_at=item['received_at'],carrier=item['quarter'],
                                     prior_basis=previous if backed else None) for x in good)
                    checks.append(dict(symbol=item['symbol'],period=item['quarter'],cells=len(good),
                                       status='accepted_cells' if good else 'unconfirmed_header_unit_or_basis'))
            out.parent.mkdir(parents=True,exist_ok=True)
            json_new(out,dict(dependencies=deps,rows=rows,assessment=checks))
    return file_reference(settings,out)
