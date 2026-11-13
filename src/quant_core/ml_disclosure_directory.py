"""按确有缺项的月份查法定公告目录，按发行人和日期连接冻结供应商版本。"""
from collections import Counter
from datetime import datetime, timezone, timedelta
from pathlib import Path
import re
import time

import duckdb
import pandas as pd
import requests

from .bulk_month import fingerprint
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .financial_filing_campaign import classify_title, date_evidence
from .financial_publication_index import DIRECTORY
from .financial_repair_pages import instrument
from .lake import json_new, sha256, utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_disclosure_queue import CONNECT, NAME, V4, bind_ref
from .ml_coverage_queue import V5
from .published_experiments import PublicationReader
from .style_coverage_sources import bind


def query_months(c,r,plan):
    bind_ref(c,r,'queue',r.json(plan)['outputs']['queue'])
    bind_ref(c,r,'dates',r.json(read(V4)['history'])['outputs']['dates'])
    core=r.json(r.json(read(V5)['evidence'])['dependencies']['financial'])
    bind(c,'panda',[r.file(p['file']) for p in core['partitions']])
    matched=c.sql("""WITH needs AS (SELECT security_id,part,max(hi) hi FROM queue GROUP BY 1,2)
        SELECT DISTINCT n.security_id,p.announced_on::DATE pub FROM needs n JOIN panda p
        ON p.stock_code=n.security_id AND p.security_id=n.security_id AND p.report_end::DATE=n.part
        ANTI JOIN dates d ON d.symbol=left(n.security_id,6) AND d.period=n.part
        WHERE p.if_adjusted=0 AND p.announced_on::DATE BETWEEN n.part AND n.hi-1 ORDER BY 2,1""").fetchall()
    return {(k,str(v)) for k,v in matched}


def page_record(raw):
    day=datetime.fromtimestamp(int(raw['announcementTime'])/1000,timezone(timedelta(hours=8))).date().isoformat()
    rel=raw.get('adjunctUrl') or ''
    if not re.fullmatch(r'finalpage/\d{4}-\d{2}-\d{2}/\d+\.[pP][dD][fF]',rel) or rel.split('/')[1]!=day:
        return None
    code=str(raw['secCode'])
    if not re.fullmatch('[036][0-9]{5}',code):
        return None
    title=re.sub('<[^>]*>','',raw['announcementTitle'])
    if instrument(title) not in ('formal_issuance','published_prospectus_intent') or '更新' in title or '修订' in title:
        return None
    return dict(symbol=code+('.SH' if code.startswith('6') else '.SZ'),pub=day,title=title,
                id=str(raw['announcementId']),url='https://static.cninfo.com.cn/'+rel,kind=instrument(title))


def collect(settings,pins):
    r=PublicationReader(settings)
    deps=dict(plan=pins['plan'],financial=r.json(read(V5)['evidence'])['dependencies']['financial'],
              dates=r.json(read(V4)['history'])['outputs']['dates'],engine=sha256(Path(__file__)))
    previous=pins.get('directory')
    prior_months={}
    prior_dir=None
    if previous:
        prev=r.json(previous)
        contents=r.json(prev['outputs']['directory'])
        if not contents['failures']:
            return previous
        broken={x[0] for x in contents['failures']}
        for pg in contents['pages']:
            path=r.file(pg)
            prior_months[path.name]=pg
        prior_dir=previous
    deps['prior']=prior_dir
    root=settings.raw/'official_filings'/NAME/'directory'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config=CONNECT) as c:
            wanted=query_months(c,r,pins['plan'])
        rows=[];pages=[]; failures=[];stats=Counter()
        with requests.Session() as client:
            client.headers.update({'Referer':'https://www.cninfo.com.cn/'})
            for month in sorted({d[:7] for _,d in wanted}):
                period=pd.Period(month,freq='M')
                bounds=period.start_time.date().isoformat()+'~'+period.end_time.date().isoformat()
                page=1; seen=set(); hits=[]
                while True:
                    form=dict(column='sse',tabName='fulltext',stock='',searchkey='招股',isHLtitle='false',
                              pageNum=page,pageSize=30,seDate=bounds)
                    dest=root/(month+'-'+str(page)+'.json')
                    if dest.name in prior_months:
                        dest=r.file(prior_months[dest.name])
                    if not dest.exists():
                        success=False
                        for attempt in range(2):
                            time.sleep(1.5+attempt)
                            stats['requests']+=1
                            try:
                                response=client.post(DIRECTORY,data=form,timeout=(8,22),allow_redirects=False)
                                stats['bytes']+=len(response.content)
                                if response.status_code in (403,429):
                                    raise PermissionError('公开目录限流 '+str(response.status_code))
                                response.raise_for_status()
                                body=response.json()
                                json_new(dest,dict(request=form,received_at=utc_now(),total=int(body['totalAnnouncement']),
                                    rows=body.get('announcements') or []))
                                success=True
                                break
                            except (requests.RequestException,KeyError,ValueError) as error:
                                failure=type(error).__name__
                        if not success:
                            failures.append([month,page,failure]);break
                    rec=read(dest)
                    if rec['request']!=form:
                        raise ValueError('目录缓存参数不一致')
                    ref=file_reference(settings,dest)
                    pages.append(ref)
                    for row in rec['rows']:
                        seen.add((str(row['secCode']),str(row['announcementId'])))
                        found=page_record(row)
                        if found and (found['symbol'],found['pub']) in wanted:
                            hits.append(dict(**found,receipt=ref,received_at=rec['received_at']))
                    if page*30>=rec['total'] or not rec['rows']:
                        if len(seen)!=rec['total']:
                            failures.append([month,page,'page_count_mismatch'])
                        else:
                            rows.extend(hits)
                        break
                    page+=1
        path=out/'directory.json'
        json_new(path,dict(months=sorted({d[:7] for _,d in wanted}),pages=pages,rows=rows,failures=failures))
        return {'directory':path},dict(**stats,issuer_dates=len(wanted),pages=len(pages),filings=len(rows),failures=len(failures))
    with exclusive_file_lock(settings.state/(NAME+'-directory.lock')):
        checkpoint(settings,r,root,deps,produce)
    return file_reference(settings,root/'manifest.json')
