"""Independent targeted originals for the baseline's missing/changed asset alerts; never used to select a holdout."""
from collections import Counter
from pathlib import Path

import duckdb
import requests

from .bulk_month import fingerprint
from .financial_exploration import inputs
from .financial_exploration_audit import pdf_record,safe_error
from .financial_exchange_directory import exchange_directory
from .financial_filing_campaign import classify_title,date_evidence
from .financial_filing_subjects import read
from .financial_repair_audit import BASE
from .financial_repair_pages import new_documents
from .lake import sha256,json_new
from .locking import exclusive_file_lock
from .market_month import file_reference


def trace_missing(settings):
    _,_,reader,_,parts,_,_=inputs(settings);base=read(BASE)
    qual=reader.json(base['quality']);audit=reader.json(base['audit'])
    deps=dict(baseline=base['quality'],audit=base['audit'],implementation=sha256(__file__))
    root=settings.reports/'financial_repair_missing_originals_v2'/fingerprint(deps)
    root.mkdir(parents=True,exist_ok=True);dest=root/'manifest.json'
    with exclusive_file_lock(root/'run.lock'):
        if dest.exists():
            for v in read(dest)['cases']:
                for o in v['originals']:
                    if 'pdf' in o:
                        reader.file(o['pdf'])
            return dest
        packages={p['package']['package_id']:p for r in audit['packages'] for p in [reader.json(r)]}
        with duckdb.connect() as con:
            alerts=con.execute("SELECT * FROM read_parquet(?) WHERE field='total_assets' AND error_dimension='omitted'",
                [str(reader.file(qual['outputs']['cells']))]).df()
            raw=con.execute('SELECT security_id,report_period,announced_on::DATE::VARCHAR AS day,total_assets,version_id FROM read_parquet(?) '
                'WHERE security_id IN (SELECT unnest(?)) ORDER BY day,version_id',[parts,sorted({packages[p]['package']['security_id'] for p in alerts.package_id})]).df()
        cache=root/'pdf';cache.mkdir(exist_ok=True);cases=[];metrics=Counter()
        for c in alerts.to_dict('records'):
            v=packages[c['package_id']];p=v['package'];code=p['stock_code']
            current=next(d['item'] for d in v['documents'] if d['item'].get('sha256')==c['pdf_sha256'])
            prior=raw[(raw.security_id==p['security_id'])&(raw.report_period==current['quarter'])&(raw.day<c['day'])].day
            targets=sorted(set([prior.min()]) if len(prior) else set())
            docs=[]
            for day in targets:
                cfg=dict(disclosure_from=day,disclosure_to=day)
                cp=root/(code+'-'+day+'.json')
                try:
                    if not cp.exists():
                        json_new(cp,exchange_directory(code,cfg,metrics,classify_title))
                    entries=read(cp)['entries']
                    for it in entries:
                        q,kind=classify_title(it['title'])
                        if q!=current['quarter'] or kind!='report' or not date_evidence(it):
                            continue
                        it=it|dict(quarter=q,kind=kind)
                        if code.endswith('.SZ') and str(it.get('publisher_id','')).isdigit():
                            it=it|dict(url='https://static.cninfo.com.cn/finalpage/'+day+'/'+str(it['publisher_id'])+'.PDF')
                        d=pdf_record(settings,it,cache,{},metrics)
                        parsed,_=new_documents(settings,[d],entries)
                        matches=[f for doc in parsed for f in doc['facts'] if f['report_period']==c['period'] and f['field']==c['field']
                            and f['scope']=='consolidated' and f.get('currency_confirmation')=='explicit']
                        docs.append(dict(title=it['title'],day=day,pdf=dict(path=d['item']['file'],sha256=d['item']['sha256']),
                            catalog=file_reference(settings,cp),status=d['status'],candidates=matches,
                            same_dated_close=len(matches)==1 and abs(matches[0]['amount_cny']-c['original_cny'])<=.011))
                except (requests.RequestException,ValueError,PermissionError,RuntimeError) as exc:
                    docs.append(dict(day=day,status=safe_error(exc)))
            cases.append(dict(stock_code=code,security_id=p['security_id'],period=c['period'],updated_on=c['day'],
                corrected_pdf=c['pdf_sha256'],corrected_page=int(c['page']),originals=docs,
                classification='original_and_updated_close_match' if any(d.get('same_dated_close') for d in docs) else 'unconfirmed_original',
                supply_same_day=False))
        json_new(dest,dict(kind='financial_repair_missing_originals_v2',dependencies=deps,cases=cases,metrics=dict(metrics)))
    return dest

