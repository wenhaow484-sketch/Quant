"""只归档 V5 单缺口清单中出现具体竞争金额的公告。"""
from collections import Counter
from hashlib import sha256 as digest
from pathlib import Path
import re

import duckdb

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .financial_filing_campaign import classify_title,pdf_bytes
from .financial_publication_index import official_copies
from .lake import json_new, utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_profit_evidence import RELEASE as V5, bind_inputs, candidates
from .replay_inputs import FrozenReader
from .style_coverage_sources import bind

NAME = 'ml_parent_profit_v6'
RELEASE = PROJECT_ROOT/'config/ml_parent_release_v6.json'
ZTE = ('000063.SZ','2019-12-31','2020-03-28','1207417943')
HUATIAN = ('000428.SZ','2023-12-31','2024-04-10','1219551583')


def worklist(con, reader, previous):
    deps = reader.json(previous['evidence'])['dependencies']
    bind_inputs(con,reader,deps)
    candidates(con)
    bind(con,'priority',[reader.file(reader.json(previous['remaining'])['outputs']['priority'])])
    bind(con,'dates',[reader.file(reader.json(deps['history'])['outputs']['dates'])])
    con.execute("""CREATE TEMP TABLE target AS SELECT w.*,p.ep AS ep_opportunity,p.roe AS roe_opportunity
        FROM wanted w JOIN priority p USING(security_id,part) WHERE w.term='parent_profit' AND (p.ep>0 OR p.roe>0)""")
    n = con.sql('SELECT count(*) FROM priority WHERE ep>0 OR roe>0').fetchall()[0][0]
    if con.sql('SELECT count(DISTINCT(security_id,part)) FROM target').fetchall()[0][0]!=n:
        raise ValueError('missing original disclosure or unique reported parent row in the V5 queue')


def conflict_documents(con):
    rows = con.sql("""SELECT DISTINCT t.security_id,t.part::VARCHAR,t.first_day::VARCHAR,e.AnnouncementID,e.Title
        FROM target t JOIN events e ON (e.security_id,e.stated_period::DATE,e.event_day::DATE)=(t.security_id,t.part,t.first_day)
        WHERE e.state_role='A' AND e.ReportObject='2' AND e.AccountingSubjectCode='B002000101'
        AND e.after_yuan IS NOT NULL AND abs(e.after_yuan-t.amt)>=0.005 ORDER BY ALL""").fetchall()
    rows += [(*ZTE,'中兴通讯2019年年度报告'),(*HUATIAN,'华天酒店2023年年度报告')]
    rows.append(('002548.SZ','2022-09-30','2022-10-29','1214965083','金新农2022年第三季度报告'))
    # 定向核查调整额未给出前后金额、且后续供方金额分歧的已知政策案例。
    rows += con.sql("""SELECT DISTINCT t.security_id,t.part::VARCHAR,t.first_day::VARCHAR,e.AnnouncementID,e.Title
        FROM target t JOIN events e ON (e.security_id,e.stated_period::DATE,e.event_day::DATE)=(t.security_id,t.part,t.first_day)
        WHERE e.AnnouncementID='1214965085' AND e.AccountingSubjectCode=t.code AND e.after_yuan IS NULL""").fetchall()
    rows += con.sql("""SELECT DISTINCT t.security_id,t.part::VARCHAR,t.first_day::VARCHAR,e.AnnouncementID,e.Title
        FROM target t JOIN events e ON (e.security_id,e.stated_period::DATE,e.event_day::DATE)=(t.security_id,t.part,t.first_day)
        WHERE e.CorrectionDescription='3' AND e.state_role='A' AND e.ReportObject='2' AND (e.AccountingSubjectCode=t.code OR
          (nullif(e.AccountingSubjectCode,'') IS NULL AND regexp_matches(e.AccountingSubject,'(归母|母公司|上市公司股东).*净利润')))
        AND e.after_yuan IS NULL AND contains(e.Title,'估计变更') AND NOT EXISTS (
            SELECT 1 FROM snapshots p JOIN dates d ON d.symbol=left(p.security_id,6) AND d.pub=p.announced_on::DATE
            WHERE p.security_id=t.security_id AND p.report_end::DATE=t.part AND p.announced_on::DATE>t.first_day
            AND p.if_adjusted=1 AND p.same_day_rows=1 AND abs(p.parent_profit-t.amt)<0.005) ORDER BY ALL""").fetchall()
    if any(not re.fullmatch(r'(?:\d{10}|\d{12})',notice or '') for _,_,_,notice,_ in rows):
        raise ValueError('unsupported public document identifier')
    return rows


def notice_url(sid,day,notice,title,folder,calls):
    if len(notice)==10:
        return f'https://static.cninfo.com.cn/finalpage/{day}/{notice}.PDF'
    q,kind=classify_title(title)
    found=official_copies(sid,[dict(announced_on=day,title=title,quarter=q,kind=kind,announcement_id=notice)],
                          dict(disclosure_from=day,disclosure_to=day),folder,calls,classify_title,read)
    if notice in found:
        return found[notice]['url']
    records=folder/(day+'_'+day+'_all.json')
    def suffix(t):
        return t[t.rfind('关于'):].replace(' ','').strip('。') if '关于' in t else t
    matches={x['url'] for x in (read(records) if records.exists() else []) if x['symbol']==sid
             and x['announced_on']==day and suffix(x['title'])==suffix(title)}
    return next(iter(matches)) if len(matches)==1 else None


def collect(settings):
    reader = FrozenReader(settings)
    previous = read(V5)
    with duckdb.connect(config={'threads':2,'memory_limit':'1400MB'}) as con:
        worklist(con,reader,previous)
        wanted = conflict_documents(con)
    root = settings.raw/'official_filings'/NAME
    root.mkdir(parents=True,exist_ok=True)
    older = reader.json(read(PROJECT_ROOT/'config/financial_release_v2.json')['core'])
    inventory = reader.json(older['dependencies']['evidence']['documents'])['files']
    cached = {x['url']:(dict(path=x['file'],sha256=x['sha256']),x.get('received_at')) for x in inventory if x.get('file')}
    cached.update({x['url']:(x['document'],x.get('received_at')) for x in reader.json(previous['documents'])['documents']
                   if x.get('document')})
    documents = []
    calls = Counter()
    with exclusive_file_lock(root/'collect.lock'):
        for sid,part,day,notice,title in wanted:
            folder = root/notice
            folder.mkdir(exist_ok=True)
            receipt = folder/'receipt.json'
            if receipt.exists():
                entry = read(receipt)
            else:
                url=notice_url(sid,day,notice,title,folder,calls)
                if not url:
                    documents.append(dict(security_id=sid,part=part,pub=day,notice=notice,title=title,
                                          status='no_unique_official_directory_match'))
                    continue
                if url in cached:
                    ref,stamp = cached[url]
                else:
                    body,download_url = pdf_bytes(url,calls,folder)
                    if download_url!=url:
                        raise ValueError('unexpected public origin')
                    stamp = utc_now()
                    path = folder/(digest(body).hexdigest()+'.pdf')
                    if not path.is_file():
                        with path.open('xb') as stream:
                            stream.write(body)
                    ref = file_reference(settings,path)
                entry = dict(security_id=sid,pub=day,notice=notice,url=url,document=ref,received_at=stamp)
                json_new(receipt,entry)
            if (entry['security_id'],entry['pub'],entry['notice'])!=(sid,day,notice) or not re.fullmatch(
                    r'https://static\.cninfo\.com\.cn/finalpage/'+day+r'/\d+\.[pP][dD][fF]',entry['url']):
                raise ValueError('cached announcement identity changed')
            reader.file(entry['document'])
            documents.append(dict(entry,part=part,title=title))
        payload = dict(previous=previous['remaining'],documents=documents)
        dest = root/('documents-'+fingerprint(payload)+'.json')
        if not dest.exists():
            json_new(dest,dict(**payload,requests=dict(calls),built_at=utc_now()))
    return file_reference(settings,dest)
