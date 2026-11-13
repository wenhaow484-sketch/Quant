"""Immutable, resumable official directory queries for all affected issuers and disclosure windows."""
from collections import Counter,defaultdict
from datetime import date,datetime,timezone,timedelta
from pathlib import Path
import re
import time

import duckdb
import requests

from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .financial_filing_campaign import classify_title
from .financial_publication_index import DIRECTORY,TYPES,LOOKUP
from .financial_repair_pages import instrument
from .lake import json_new,sha256,utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_queue import NAME,read,bind_ref,CONNECT
from .ml_disclosure_queue import V4, RELEASE as V8
from .published_experiments import PublicationReader

LIST='https://www.cninfo.com.cn/new/data/szse_stock.json'
SHANGHAI=timezone(timedelta(hours=8))


def normalize(row):
    sid=row['secCode']
    if not re.fullmatch('[036][0-9]{5}',sid):
        return None
    day=datetime.fromtimestamp(int(row['announcementTime'])/1000,SHANGHAI).date().isoformat()
    title=re.sub('<[^>]*>','',row['announcementTitle'])
    part,kind=classify_title(title)
    offering=instrument(title)
    rel=row.get('adjunctUrl') or ''
    url=('https://static.cninfo.com.cn/'+rel) if re.fullmatch(r'finalpage/\d{4}-\d{2}-\d{2}/[0-9]+\.[pP][dD][fF]',rel) else ''
    return dict(symbol=sid+('.SH' if sid.startswith('6') else '.SZ'),announced_on=day,title=title,quarter=part,
                kind=kind,offering=offering,announcement_id=str(row['announcementId']),url=url)


class PublicDirectory:
    def __init__(self,root):
        self.root=root
        self.root.mkdir(parents=True,exist_ok=True)
        self.http=requests.Session()
        self.http.headers.update({'Referer':'https://www.cninfo.com.cn/'})
        self.next=0.
        self.denied=None

    def fetch(self,url,form):
        identity=dict(url=url,params=form)
        dest=self.root/(fingerprint(identity)+'.json')
        if dest.is_file():
            rec=read(dest)
            if rec['request']!=identity:
                raise ValueError('Cached official query differs')
            return rec
        if self.denied:
            return dict(error=self.denied,request=identity,attempts=0)
        for attempt in range(1,3):
            time.sleep(max(0,self.next-time.monotonic()))
            self.next=time.monotonic()+1.4
            try:
                resp=self.http.get(url,timeout=(7,18),allow_redirects=False) if form is None else self.http.post(
                    url,data=form,timeout=(7,20),allow_redirects=False)
                if resp.status_code in (403,429):
                    self.denied='official_directory_http_'+str(resp.status_code)
                    err=self.denied
                    break
                resp.raise_for_status()
                body=resp.json()
                rec=dict(request=identity,body=body,received_at=utc_now(),attempts=attempt,bytes=len(resp.content))
                json_new(dest,rec)
                return rec
            except (requests.RequestException,ValueError) as exc:
                err=type(exc).__name__
        rec=dict(error=err,request=identity,attempts=attempt,received_at=utc_now())
        json_new(dest,rec)
        return rec


def queries(c):
    # Search each original or comparative period from period end through its last affected signal.
    # For a missing main publication cover earlier eligible reports plus IPO disclosures.
    rows=c.sql("""SELECT DISTINCT left(stock_code,6) code,CASE WHEN term='main_disclosure' THEN
        date_trunc('quarter',lo-250) ELSE date_trunc('quarter',part) END AS lo,
        date_trunc('quarter',hi) hi FROM q WHERE term<>'market_cap' AND (part IS NOT NULL OR term='main_disclosure')""").fetchall()
    spans=defaultdict(set)
    for code,lo,hi in rows:
        y,m=lo.year,lo.month
        while (y,m)<=(hi.year,hi.month):
            spans[y,(m-1)//3+1].add(code)
            m+=3
            if m>12:y+=1;m-=12
    return spans


def directory(settings,pins):
    r=PublicationReader(settings)
    base=read(V8)
    deps=dict(plan=pins['plan'],v8_offers=base['directory'],engine=sha256(Path(__file__)))
    root=settings.raw/'official_filings'/NAME/'directory'/fingerprint(deps)
    def produce(out):
        http=PublicDirectory(root/'pages');ledger=[];found={}
        def fetch(url,form):
            rec=http.fetch(url,form)
            source=root/'pages'/(fingerprint(dict(url=url,params=form))+'.json')
            ledger.append(dict(reference=file_reference(settings,source) if source.is_file() else None,request=dict(url=url,params=form),
                requests=rec.get('attempts',0),bytes=rec.get('bytes',0),error=rec.get('error')))
            return rec
        with duckdb.connect(config=CONNECT) as c:
            bind_ref(c,r,'q',r.json(pins['plan'])['outputs']['needs'])
            spans=queries(c)
        wanted=set.union(*spans.values())
        result=fetch(LIST,None)
        orgs=defaultdict(set); failures=[]
        for row in result.get('body',{}).get('stockList',[]):
            if row['code'] in wanted and re.fullmatch('[A-Za-z0-9]+',row['orgId']):
                orgs[row['code']].add(row['orgId'])
        for code in sorted(wanted-orgs.keys()):
            res=fetch(LOOKUP,dict(keyWord=code,maxSecNum=30,maxListNum=5))
            for row in res.get('body',[]):
                if row.get('code')==code and re.fullmatch('[A-Za-z0-9]+',row['orgId']):
                    orgs[code].add(row['orgId'])
            if not orgs[code]:
                failures.append(dict(codes=[code],error=res.get('error','issuer_identifier_unresolved')))
        for (year,quarter),codes in sorted(spans.items()):
            m=quarter*3
            first=date(year,m-2,1);last=date(year+(m==12),1 if m==12 else m+1,1)-timedelta(days=1)
            # Stop at the research cut-off even if the quarter extends beyond it.
            end=min(last,date(2026,10,31))
            ordered=sorted((code,org) for code in codes for org in orgs[code])
            for offset in range(0,len(ordered),24):
                group=ordered[offset:offset+24];code_set={code for code,_ in group}
                fields=dict(column='sse',tabName='fulltext',isHLtitle='false',stock=';'.join(c+','+o for c,o in group),
                            category=TYPES,seDate=str(first)+'~'+str(end),pageSize=30)
                page=1;seen=set();total=None;problem=None
                while not problem:
                    res=fetch(DIRECTORY,dict(fields,pageNum=page))
                    if 'error' in res:
                        problem=res['error'];break
                    body=res['body'];items=body.get('announcements') or []
                    if total is None:total=int(body['totalAnnouncement'])
                    if total!=int(body['totalAnnouncement']):
                        problem='unstable_directory_count';break
                    for row in items:
                        if row['secCode'] not in code_set:
                            problem='issuer_filter_mismatch';break
                        seen.add((row['secCode'],str(row['announcementId'])))
                        item=normalize(row)
                        if item and str(first)<=item['announced_on']<=str(end):
                            item['received_at']=res['received_at']
                            found[item['symbol'],item['announcement_id']]=item
                    if len(seen)==total:break
                    if not items or page*30>=total:
                        problem='incomplete_pagination';break
                    page+=1
                if problem:
                    failures.append(dict(codes=sorted(code_set),lo=str(first),hi=str(end),page=page,error=problem))
            print(f'{year}Q{quarter}: {len(found)} matched directory documents, {len(ledger)} requests/receipts',flush=True)
        old=r.json(r.json(base['directory'])['outputs']['directory'])
        for v in old['rows']:
            rec=dict(symbol=v['symbol'],announced_on=v['pub'],title=v['title'],quarter=None,kind='offering',offering=v['kind'],
                     announcement_id=v['id'],url=v['url'],received_at=v['received_at'])
            found[rec['symbol'],rec['announcement_id']]=rec
        f=out/'directory.json';g=out/'receipts.json'
        json_new(f,dict(documents=list(found.values()),failures=failures));json_new(g,ledger)
        return {'directory':f,'receipts':g},dict(documents=len(found),issuers=len(wanted),failed_queries=len(failures),
            requests=sum(x['requests'] for x in ledger),bytes=sum(x['bytes'] for x in ledger))
    with exclusive_file_lock(settings.state/(NAME+'-directory.lock')):
        checkpoint(settings,r,root,deps,produce)
    return file_reference(settings,root/'manifest.json')
