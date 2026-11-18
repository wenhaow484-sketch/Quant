"""Follow exact pre-IPO reviewed-report citations found in three frozen listing notices."""
import inspect
from datetime import date
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .financial_disclosure import compact
from .financial_publication_index import DIRECTORY
from .lake import json_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_index import PublicDirectory, normalize
from .ml_complete_queue import CONNECT, RELEASE as V9, read
from .ml_disclosure_evidence import public_rows
from .published_experiments import PublicationReader
from .style_panel import save
from .target_recovery_acquisition import CELL_SCHEMA, INPUTS, acquire
from .target_recovery_queue import NAME
from .target_recovery_revenue import _offer_table, _scan_offer

# These three notices mention the actual target quarter on a financial review page.
CASES = {'605183.SH':('2020-09-30',28), '301212.SZ':('2021-09-30',26), '688609.SH':('2020-09-30',34)}


def publish_reviewed_statements(settings):
    import fitz
    reader = PublicationReader(settings)
    inputs=read(INPUTS)
    v9=read(V9)
    deps=dict(queue=inputs['queue'],notices=inputs['offering_reports'],directory=v9['directory_base'],
              engine=sha256(Path(__file__)),parser=fingerprint([inspect.getsource(f) for f in (_scan_offer,_offer_table)]))
    root=settings.reports/NAME/'review_annexes'/fingerprint(deps)
    raw=settings.raw/'official_filings'/NAME/'review_annexes'
    def produce(out):
        http=PublicDirectory(raw/'queries')
        urls={}
        lookups=reader.json(reader.json(deps['directory'])['outputs']['receipts'])
        orgs={sid:set() for sid in CASES}
        for log in lookups:
            req=log['request']
            if req['url']!=DIRECTORY:
                continue
            for pair in req['params']['stock'].split(';'):
                code,org=pair.split(',')
                for sid in CASES:
                    if code==sid[:6]: orgs[sid].add(org)
        original=reader.json(reader.json(deps['notices'])['outputs']['receipts'])
        results,cells=[],[]
        for sid,(period,page) in CASES.items():
            notice=next(rec for rec in original if rec['sid']==sid)
            with fitz.open(reader.file(notice['document'])) as doc:
                body=compact(doc[page-1].get_text())
                if not ('审阅' in body or '资产' in body):
                    raise ValueError('Referenced listing notice page changed')
            if len(orgs[sid])!=1:
                raise ValueError('Unresolved exchange directory identity')
            form=dict(column='sse',tabName='fulltext',isHLtitle='false',stock=sid[:6]+','+next(iter(orgs[sid])),
                      searchkey='审阅报告',seDate=period+'~'+notice['pub'],pageSize=30,pageNum=1)
            rec=http.fetch(DIRECTORY,form)
            path=http.root/(fingerprint(dict(url=DIRECTORY,params=form))+'.json')
            rows=rec.get('body',{}).get('announcements') or []
            if len(rows)!=rec.get('body',{}).get('totalAnnouncement',0):
                raise ValueError('Incomplete review-annex directory')
            result=dict(sid=sid,notice=notice['document'],page=page,period=period,rows=len(rows),
                        requests=rec.get('attempts',0),bytes=rec.get('bytes',0),error=rec.get('error'),
                        directory=file_reference(settings,path) if path.exists() else None)
            results.append(result)
            for row in rows:
                item=normalize(row)
                if (not item or item['symbol']!=sid or not item['url'] or row['orgId'] not in orgs[sid]
                    or not period<=item['announced_on']<=notice['pub'] or '审阅' not in item['title']):
                    continue
                urls[item['url']]=(item,period)
        for item,period in urls.values():
            rec=acquire(settings,reader,raw/'pdfs',item)
            result=dict(rec)
            results.append(result)
            if rec.get('document'):
                ref=rec['document']
                job=(item['symbol'],date.fromisoformat(item['announced_on']),rec['id'],ref['sha256'],rec['url'],
                     reader.file(ref),rec['received'],[(period,t) for t in ('assets','parent_equity','revenue')],[])
                rows,status=_scan_offer(job)
                cells.extend(rows)
                result['parse_status']=status
        with duckdb.connect(config=CONNECT) as con:
            paths=dict(receipts=out/'receipts.json',printed=out/'printed.parquet')
            public_rows(con,cells,'cells',CELL_SCHEMA)
            save(con,'SELECT DISTINCT * FROM cells ORDER BY ALL',paths['printed'])
            json_new(paths['receipts'],results)
        return paths,dict(issuers=len(CASES),identified=len(urls),cells=len(cells),requests=sum(z['requests'] for z in results),
                          bytes=sum(z.get('response_bytes',z.get('bytes',0)) for z in results))
    with exclusive_file_lock(settings.state/(NAME+'-review-annexes.lock')):
        checkpoint(settings,reader,root,deps,produce)
    return file_reference(settings,root/'manifest.json')
