"""Check listing notices for dated financial statements covering the missing pre-IPO period."""
from collections import defaultdict
from datetime import date
from pathlib import Path
import inspect

import duckdb

from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .financial_filing_campaign import date_evidence
from .lake import json_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_queue import CONNECT, RELEASE as V9, bind_ref, read
from .ml_disclosure_evidence import public_rows
from .published_experiments import PublicationReader
from .style_panel import save
from .target_recovery_acquisition import CELL_SCHEMA, INPUTS, acquire
from .target_recovery_queue import NAME
from .target_recovery_revenue import _offer_table, _scan_offer


def publish_offers(settings):
    inputs = read(INPUTS)
    reader = PublicationReader(settings)
    v9 = read(V9)
    deps = dict(queue=inputs['queue'],review=inputs['local_report_review'],directory=v9['directory'],
                engine=sha256(Path(__file__)),acquisition=sha256(Path(__file__).with_name('target_recovery_acquisition.py')),
                parser=fingerprint([inspect.getsource(f) for f in (_offer_table,_scan_offer)]))
    root = settings.reports/NAME/'target_offers'/fingerprint(deps)
    def produce(out):
        with duckdb.connect(config=CONNECT) as con:
            bind_ref(con,reader,'days',reader.json(deps['queue'])['outputs']['days'])
            bind_ref(con,reader,'audit',reader.json(deps['review'])['outputs']['original_audit'])
            docs = reader.json(reader.json(deps['directory'])['outputs']['directory'])['documents']
            missing = defaultdict(set)
            for doc_id,part in con.execute("""SELECT DISTINCT a.doc_id,last_day(d.report_period-INTERVAL '1 year') AS prior_end
                FROM days d JOIN audit a ON a.sid=d.security_id AND a.pub>=last_day(d.report_period-INTERVAL '1 year')
                AND a.pub<=d.report_period WHERE d.cohort='profit_revenue' AND a.status='no_cache_or_receipt' AND a.offering""").fetchall():
                missing[doc_id].add(part)
            rows,receipts=[],[]
            for doc in docs:
                did=fingerprint([doc['symbol'],doc['announced_on'],doc['url']])
                if did not in missing or not date_evidence(doc) or doc.get('offering')!='formal_issuance' or '上市公告书' not in doc['title']:
                    continue
                rec=acquire(settings,reader,settings.raw/'official_filings'/NAME/'matched_offers',doc)
                receipts.append(dict(rec))
                if rec.get('document'):
                    ref=rec['document']
                    job=(doc['symbol'],date.fromisoformat(doc['announced_on']),did,ref['sha256'],doc['url'],reader.file(ref),
                         rec['received'],[(str(part),term) for part in missing[did] for term in ('assets','parent_equity','revenue')],[])
                    cells,status=_scan_offer(job)
                    rows.extend(cells)
                    receipts[-1]['parse_status']=status
            paths=dict(printed=out/'printed.parquet',receipts=out/'receipts.json')
            public_rows(con,rows,'cells',CELL_SCHEMA)
            save(con,'SELECT DISTINCT * FROM cells ORDER BY ALL',paths['printed'])
            json_new(paths['receipts'],receipts)
            return paths,dict(matches=len(receipts),files=sum(bool(x.get('document')) for x in receipts),
                requests=sum(x['requests'] for x in receipts),bytes=sum(x['response_bytes'] for x in receipts),cells=len(rows))
    with exclusive_file_lock(settings.state/(NAME+'-listing-notices.lock')):
        checkpoint(settings,reader,root,deps,produce)
    return file_reference(settings,root/'manifest.json')
