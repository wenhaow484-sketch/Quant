"""Only the two predeclared gaps in issuer originals; completed historical samples remain read-only."""
from collections import Counter

import requests

from .financial_balance_probe import POLICY
from .financial_exchange_directory import exchange_directory
from .financial_exploration_audit import pdf_record, safe_error
from .financial_filing_campaign import classify_title, date_evidence
from .financial_filing_subjects import read
from .financial_publication_index import official_copies
from .lake import json_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .replay_inputs import FrozenReader


def originals(settings):
    reader = FrozenReader(settings)
    root = settings.reports/'balance_originals_v1'/sha256(POLICY)[:16]
    cache = root/'pdf'
    cache.mkdir(parents=True, exist_ok=True)
    dest = root/'originals.json'
    with exclusive_file_lock(root/'collect.lock'):
        if dest.exists():
            for c in read(dest)['cases']:
                reader.file(c['catalog'])
                for it in c['documents']:
                    reader.file(dict(path=it['file'],sha256=it['sha256']))
            return dest
        metrics, cases = Counter(), []
        for code,q,day in read(POLICY)['target_originals']:
            catalog = root/(code+'-'+day+'.json')
            if not catalog.exists():
                rows = exchange_directory(code,dict(disclosure_from=day,disclosure_to=day),metrics,classify_title)
                json_new(catalog,rows)
            entries = read(catalog)['entries']
            docs,errors = [],[]
            for it in entries:
                fq,kind=classify_title(it['title'])
                if it['announced_on']!=day or fq!=q or kind not in ('report','corrected_report') or not date_evidence(it):
                    continue
                it=it|dict(quarter=q,kind=kind)
                if code.endswith('.SH'):
                    copies=official_copies(code,[it],dict(disclosure_from=day,disclosure_to=day),
                                           root/(code+'-index'),metrics,classify_title,read)
                    if it['announcement_id'] in copies:
                        it=it|dict(directory_url=it['url'],url=copies[it['announcement_id']]['url'])
                if code.endswith('.SZ') and str(it.get('publisher_id','')).isdigit():
                    it=it|dict(url='https://static.cninfo.com.cn/finalpage/'+day+'/'+str(it['publisher_id'])+'.PDF')
                try:
                    docs.append(pdf_record(settings,it,cache,{},metrics)['item'])
                except (requests.RequestException, ValueError, RuntimeError) as exc:
                    errors.append(dict(id=it['announcement_id'], error=safe_error(exc)))
            cases.append(dict(stock_code=code,period=q,day=day,documents=docs,errors=errors,
                              catalog=file_reference(settings,catalog)))
        if any(not c['documents'] and c['errors'] for c in cases):
            raise RuntimeError('target PDF acquisition incomplete; reuse the same catalog and PDF cache')
        json_new(dest,dict(policy=sha256(POLICY),cases=cases,metrics=dict(metrics)))
    return dest
