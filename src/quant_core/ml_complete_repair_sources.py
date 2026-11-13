"""Find originals for V8 future-value conflicts; send PDFs to the existing single collector."""
import argparse
from collections import defaultdict
import json
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .config import load_settings
from .financial_filing_campaign import date_evidence
from .lake import sha256
from .ml_complete_filings import quarter_end
from .ml_complete_independent import original_documents
from .ml_complete_index import DIRECTORY, LIST, LOOKUP, PublicDirectory, normalize
from .ml_complete_queue import RELEASE, read
from .published_experiments import PublicationReader


def catalog_ids(reader,pins):
    ids = defaultdict(set)
    base = reader.json(pins['directory_base'])
    for rec in reader.json(base['outputs']['receipts']):
        request=rec['request']
        if request['url']==LIST and rec['reference']:
            body=reader.json(rec['reference']).get('body',{})
            for item in body.get('stockList',[]):
                ids[item['code']].add(item['orgId'])
        elif request['url']==DIRECTORY:
            for pair in request['params']['stock'].split(';'):
                code,org=pair.split(',')
                ids[code].add(org)
    return ids


def exact_directory(client,ids,sid,part,day):
    """One issuer, all document types on the exact day, check complete pagination and identity."""
    code=sid[:6]
    requests=[]
    def fetch(endpoint,params):
        record=client.fetch(endpoint,params)
        path=client.root/(fingerprint(dict(url=endpoint,params=params))+'.json')
        requests.append(dict(endpoint=endpoint,params=params,page=path.name,sha256=sha256(path) if path.exists() else None,
                             error=record.get('error'),attempts=record.get('attempts',0),bytes=record.get('bytes',0)))
        return record
    if not ids[code]:
        rec=fetch(LOOKUP,dict(keyWord=code,maxSecNum=30,maxListNum=5))
        if rec.get('error'):
            return [],rec['error'],requests
        ids[code].update(x['orgId'] for x in rec['body'] if x.get('code')==code and x.get('orgId'))
    if len(ids[code])!=1:
        return [],'issuer_identifier_unresolved',requests
    org=next(iter(ids[code]))
    seen=set()
    found=[]
    corrections=[]
    form=dict(column='sse',tabName='fulltext',isHLtitle='false',stock=code+','+org,seDate=day+'~'+day,pageSize=30)
    page,total=1,None
    while True:
        rec=fetch(DIRECTORY,dict(form,pageNum=page))
        if rec.get('error'):
            return [],rec['error'],requests
        body=rec['body'];n=int(body['totalAnnouncement']);rows=body.get('announcements') or []
        if total is not None and total!=n:
            return [],'unstable_directory_count',requests
        total=n
        for row in rows:
            if row.get('secCode')!=code or row.get('orgId')!=org:
                return [],'issuer_filter_mismatch',requests
            seen.add(str(row['announcementId']))
            x=normalize(row)
            if (x and x['symbol']==sid and x['announced_on']==day and x.get('quarter') and
                    str(quarter_end(x['quarter']))==part and x.get('kind') in ('report','corrected_report') and
                    not any(s in x['title'] for s in ('英文','摘要','报告正文')) and date_evidence(x)):
                found.append(dict(x,received_at=rec['received_at']))
            if (x and x['symbol']==sid and x['announced_on']==day and date_evidence(x)
                    and x['kind'] in ('unassigned_correction','correction_notice') and '差错' in x['title']
                    and not any(term in x['title'] for term in ('董事会','监事会','独立董事','意见'))):
                corrections.append(dict(x,kind='correction_notice',repair_target_part=part,received_at=rec['received_at']))
        if len(seen)==total:
            return found or corrections,('located' if found else 'correction_scope_requires_original'
                if corrections else 'no_matching_full_report_on_official_day'),requests
        if not rows or page*30>=total:
            return [],'incomplete_official_pagination',requests
        page+=1


def prepare_sources(reader,pins,review_file,workspace,online=False):
    with duckdb.connect() as c:
        c.read_parquet(str(review_file)).create_view('review')
        groups=c.execute("""SELECT security_id,part,public_day,report_period,term,
            min(trade_date),max(trade_date),count(DISTINCT trade_date) FROM review GROUP BY 1,2,3,4,5 ORDER BY 1,2,3,4,5""").fetchall()
    terms=defaultdict(list)
    for sid,part,pub,main,term,lo,hi,days in groups:
        terms[sid,str(part),str(pub)].append(dict(report_period=str(main),term=term,lo=str(lo),hi=str(hi),days=days))
    docs=original_documents(reader,pins,set(terms))
    ids=catalog_ids(reader,pins) if online else {}
    client=PublicDirectory(workspace/'pages') if online else None
    targets=[];ledger=[]
    for key,fields in sorted(terms.items()):
        candidates=list(docs.get(key,{}).values())
        state='original_available' if any(x.get('document') for x in candidates) else 'located_for_single_pdf_queue'
        if not candidates:
            if online:
                candidates,state,receipts=exact_directory(client,ids,*key)
                ledger.extend(receipts)
            else:
                state='requires_official_directory_lookup'
        targets.append(dict(security_id=key[0],part=key[1],pub=key[2],fields=fields,state=state,documents=candidates))
    # Quarterly reports often need an earlier half-year/annual currency witness.
    # Reuse cached statements where possible, otherwise queue one recent earlier report.
    basis_rows=reader.json(reader.json(pins['directory'])['outputs']['directory'])['documents']
    current=list(targets)
    basis_needed=defaultdict(list)
    for x in current:
        if x['part'][5:7] not in ('03','09') or not x['documents']:
            continue
        sources=[y for y in basis_rows if y['symbol']==x['security_id'] and y.get('kind')=='report'
                 and y.get('quarter') and y['quarter'].endswith(('q2','q4')) and y['announced_on']<x['pub']
                 and not any(s in y['title'] for s in ('摘要','英文','报告正文')) and date_evidence(y)]
        if sources:
            prev=max(sources,key=lambda y:y['announced_on'])
            basis_needed[prev['symbol'],str(quarter_end(prev['quarter'])),prev['announced_on']].append(x)
    basis=original_documents(reader,pins,set(basis_needed))
    for key,dependents in sorted(basis_needed.items()):
        if key in terms:
            continue
        items=list(basis.get(key,{}).values())
        if items:
            lo=min(x['pub'] for x in dependents)
            targets.append(dict(security_id=key[0],part=key[1],pub=key[2],state='earlier_currency_witness',documents=items,
                fields=[dict(report_period=key[1],term='currency_basis',lo=lo,hi=lo,days=0)]))
    return dict(baseline=pins['baseline'],directory=pins['directory'],source_sha256=sha256(review_file),
                source_keys=len(terms),targets=targets,requests=ledger)


def add_repair_links(con,items,bundle):
    """After target_rows builds links, call here and use the returned refreshed ranking."""
    for target in bundle['targets']:
        for doc in target['documents']:
            role_part = doc.get('repair_target_part') or str(quarter_end(doc['quarter']))
            if (doc['symbol'],doc['announced_on'],role_part)!=(
                    target['security_id'],target['pub'],target['part']) or not date_evidence(doc):
                raise ValueError('Repair document does not match the frozen target')
            key=fingerprint([doc['symbol'],doc['announced_on'],doc['url']])
            if key not in items:
                items[key]=dict(doc)
                con.execute('INSERT INTO documents VALUES (?,?,?,?,?,?,?,?)',[key,doc['symbol'],doc['announced_on'],
                    quarter_end(doc.get('quarter')),doc.get('repair_target_part'),doc['kind'],False,bool(doc.get('document'))]).fetchall()
            for field in target['fields']:
                con.execute("""INSERT INTO links SELECT ?,?,?::DATE,NULL::VARCHAR,?,?::DATE,?::DATE,?::DATE,?,0
                    WHERE NOT EXISTS(SELECT 1 FROM links WHERE id=? AND stock_code=? AND report_period=?::DATE
                    AND term=? AND part=?::DATE AND lo=?::DATE AND hi=?::DATE)""",
                    [key,doc['symbol'],field['report_period'],field['term'],target['part'],field['lo'],field['hi'],field['days'],
                     key,doc['symbol'],field['report_period'],field['term'],target['part'],field['lo'],field['hi']]).fetchall()
    return con.execute("""SELECT id,max(joint_weight) joint,max(weight) weight,count(DISTINCT term) fields
        FROM links GROUP BY id ORDER BY joint DESC,weight DESC,fields DESC,id""").fetchall()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--review',type=Path,required=True)
    parser.add_argument('--out-dir',type=Path,required=True)
    parser.add_argument('--query-directory',action='store_true')
    args=parser.parse_args()
    args.out_dir.mkdir(exist_ok=True,parents=True)
    bundle=prepare_sources(PublicationReader(load_settings()),read(RELEASE),args.review,args.out_dir,args.query_directory)
    path=args.out_dir/(('directory-' if args.query_directory else 'offline-')+fingerprint(bundle)+'.json')
    if not path.exists():
        path.write_text(json.dumps(bundle,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(dict(original_keys=bundle['source_keys'],scheduled_documents=sum(len(x['documents']) for x in bundle['targets']),
        missing=sum(not x['documents'] for x in bundle['targets']),directory_requests=sum(r['attempts'] for r in bundle['requests']),
        bundle_sha256=sha256(path)),indent=2))
