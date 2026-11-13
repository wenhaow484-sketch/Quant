"""Complete the issuer's stock-exchange directory coverage for missing main reports."""
from collections import Counter
from datetime import date
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .financial_repair_pages import instrument
from .identity_alias import EFFECTIVE, OFFICIAL_SHA
from .lake import json_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_index import DIRECTORY, PublicDirectory, normalize
from .ml_complete_queue import NAME, CONNECT, read
from .ml_disclosure_queue import RELEASE as V8
from .published_experiments import PublicationReader
from .style_coverage_sources import bind


def supplement_directory(settings,pins):
    reader=PublicationReader(settings)
    parent=pins['regular_directory']
    index=reader.json(parent)
    old=reader.json(index['outputs']['directory'])
    dependencies=dict(index=parent,financial=pins['local_panel'],offers=read(V8)['directory'],engine=sha256(Path(__file__)))
    root=settings.raw/'official_filings'/NAME/'offers'/fingerprint(dependencies)
    def produce(out):
        merged={(d['symbol'],d['announcement_id']):d for d in old['documents']}
        base=reader.json(pins['directory_base'])
        org={}
        for rec in reader.json(base['outputs']['receipts']):
            if rec['request']['url']==DIRECTORY:
                for entry in rec['request']['params']['stock'].split(';'):
                    code,issuer=entry.split(',')
                    if code in org and org[code]!=issuer:
                        raise ValueError('Competing issuer identities in official requests')
                    org[code]=issuer
        # Reconcile the six remaining pagination exceptions by the actual returned historical
        # code and verified exchange change date. Always keep the code printed on the filing.
        historic=read(settings.reports/'june_universe_review_503ed8bbd347fb80816f0872c056ba832f9aa52379def29432ed95e6cd3874a9.json')
        proof=next(v for v in historic['official_sources'] if v['evidence_id']=='000043_code_retired_20191216')
        reader.file(dict(path=proof['path'],sha256=proof['sha256']))
        known=[('000043','001914','2019-12-16',proof['sha256']),('300114','302132',EFFECTIVE,OFFICIAL_SHA)]
        aliases=[];failures=[]
        logs=reader.json(index['outputs']['receipts'])
        for bad in old['failures']:
            sym,=bad['codes']
            hit=[x for x in logs if x['request']['stock'].startswith(sym+',')
                 and x['request']['seDate']==bad['lo']+'~'+bad['hi']]
            if len(hit)!=1 or not hit[0].get('reference'):
                failures.append(bad)
                continue
            rec=reader.json(hit[0]['reference'])
            ans=rec.get('body',{}).get('announcements') or []
            if not ans or len({str(x['announcementId']) for x in ans})!=rec['body']['totalAnnouncement']:
                failures.append(bad)
                continue
            matched=[]
            for a in ans:
                x=normalize(a)
                if not x:break
                bridge=next((p for p in known if set((sym,a['secCode']))==set(p[:2]) and
                    a['secCode']==(p[0] if x['announced_on']<p[2] else p[1])),None)
                if not bridge or a.get('orgId')!=org.get(sym) or not bad['lo']<=x['announced_on']<=bad['hi']:break
                matched.append(dict(x,received_at=rec['received_at']))
            if len(matched)!=len(ans):
                failures.append(bad)
                continue
            for x in matched:
                merged[x['symbol'],x['announcement_id']]=x
            aliases.append(dict(window=bad,receipt=hit[0]['reference'],files=len(matched),official_sha=bridge[-1]))
        prior=reader.json(reader.json(read(V8)['directory'])['outputs']['directory'])
        monthset=set(prior['months'])
        # The nationwide V8 prospectus query stopped in June. Search the missing months only
        # for issuers with a still-unexplained clock; look for both final prospectuses and listing notices.
        http=PublicDirectory(root/'pages')
        opt=[]
        with duckdb.connect(config=CONNECT) as c:
            data=reader.json(pins['local_panel'])
            bind(c,'gaps',[reader.file(reader.json(m)['outputs']['gap_decisions']) for m in data['months'].values()])
            intervals=c.execute("""SELECT stock_code,min(trade_date::DATE)-250,max(trade_date::DATE)
                FROM gaps WHERE reason IN ('report_not_yet_public_in_csmar','no_matching_publication_in_csmar',
                    'report_clock_or_identity','identity_or_main_report_link_unresolved','no_public_report_inside_250_in_csmar')
                GROUP BY stock_code ORDER BY 1""").fetchall()
        for code,lo,hi in intervals:
            if code[:6] not in org:
                failures.append(dict(codes=[code[:6]],lo=str(lo),hi=str(hi),error='no_issuer_for_offering_lookup'))
                continue
            for keyword in ('招股','上市公告书'):
                start=lo
                if keyword=='招股':
                    while start<=hi and str(start)[:7] in monthset:
                        start=date(start.year+(start.month==12),start.month%12+1,1)
                    if start>hi:continue
                # Listing announcements can include an independently dated statement after the prospectus.
                params=dict(column='sse',tabName='fulltext',isHLtitle='false',stock=code[:6]+','+org[code[:6]],
                    searchkey=keyword,seDate=str(start)+'~'+str(hi),pageSize=30)
                seen=set();total=None;page=1
                while True:
                    form=dict(params,pageNum=page);rec=http.fetch(DIRECTORY,form)
                    path=http.root/(fingerprint(dict(url=DIRECTORY,params=form))+'.json')
                    opt.append(dict(request=form,reference=file_reference(settings,path) if path.is_file() else None,
                        requests=rec.get('attempts',0),bytes=rec.get('bytes',0),error=rec.get('error')))
                    problem=rec.get('error')
                    if not problem:
                        body=rec['body'];rows=body.get('announcements') or []
                        count=int(body['totalAnnouncement'])
                        if (total is not None and total!=count) or any(a['secCode']!=code[:6] for a in rows):
                            problem='offering_issuer_or_count_conflict'
                        else:
                            total=count
                            for a in rows:
                                seen.add(str(a['announcementId']));x=normalize(a)
                                if x and x['offering'] in ('formal_issuance','published_prospectus_intent','financial_review_attachment'):
                                    merged[x['symbol'],x['announcement_id']]=dict(x,kind='offering',received_at=rec['received_at'])
                            if len(seen)==total:break
                            if not rows or page*30>=total:problem='offering_incomplete_pagination'
                    if problem:
                        failures.append(dict(codes=[code[:6]],lo=str(start),hi=str(hi),keyword=keyword,page=page,error=problem))
                        break
                    page+=1
        p=out/'directory.json';m=out/'receipts.json'
        json_new(p,dict(documents=list(merged.values()),failures=failures,identity_reconciliations=aliases))
        json_new(m,opt)
        return dict(directory=p,receipts=m),dict(original_requests=index['statistics']['original_requests']+index['statistics']['requests'],
            requests=sum(x['requests'] for x in opt),bytes=sum(x['bytes'] for x in opt),documents=len(merged),
            aliases=len(aliases),failed_queries=len(failures),issuer_windows=len(intervals))
    with exclusive_file_lock(settings.state/(NAME+'-offers.lock')):
        checkpoint(settings,reader,root,dependencies,produce)
    return file_reference(settings,root/'manifest.json')
