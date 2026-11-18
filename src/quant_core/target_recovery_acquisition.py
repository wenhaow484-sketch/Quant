"""Acquire missing dated periodic reports matched to a specific target and signal interval."""
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_indicator_history import checkpoint
from .financial_filing_campaign import date_evidence, pdf_bytes
from .lake import json_new, sha256, utc_now
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_filings import parse_file, quarter_end
from .ml_complete_queue import CONNECT, RELEASE as V9, bind_ref, read
from .ml_disclosure_evidence import public_rows
from .published_experiments import PublicationReader
from .style_panel import save
from .target_recovery_queue import NAME

INPUTS = PROJECT_ROOT/'config/target_recovery_inputs_v1.json'
CELL_SCHEMA = dict(sid='VARCHAR',part='DATE',term='VARCHAR',pub='DATE',amt='DECIMAL(32,2)',carrier='DATE',
                   doc_id='VARCHAR',sha='VARCHAR',url='VARCHAR',witness='VARCHAR',received='VARCHAR',origin='VARCHAR')


def acquire(settings, reader, raw_root, item):
    key = fingerprint([item['symbol'],item['announced_on'],item['url']])
    folder = raw_root/key[:2]/key
    receipt = folder/'receipt.json'
    if receipt.is_file():
        record = read(receipt)
        if record['url']!=item['url'] or record['id']!=key:
            raise ValueError('Cached acquisition belongs to a different document')
        if record.get('document'):
            reader.file(record['document'])
        return record
    folder.mkdir(parents=True,exist_ok=True)
    metrics = Counter()
    record = dict(id=key,sid=item['symbol'],pub=item['announced_on'],url=item['url'])
    try:
        data,_ = pdf_bytes(item['url'],metrics,raw_root)
        if not data.startswith(b'%PDF-'):
            raise ValueError('response_not_pdf')
        from hashlib import sha256 as hash_bytes
        path = folder/(hash_bytes(data).hexdigest()+'.pdf')
        if not path.exists():
            with path.open('xb') as stream:
                stream.write(data)
        ref = file_reference(settings,path)
        if ref['sha256']!=hash_bytes(data).hexdigest():
            raise ValueError('download_digest_mismatch')
        record.update(document=ref,received=utc_now(),status='downloaded')
    except (ValueError,PermissionError) as error:
        record.update(status=str(error),received=utc_now())
    record.update(requests=metrics['requests'],response_bytes=metrics['response_bytes'])
    json_new(receipt,record)
    return record


def publish_acquisition(settings):
    reader = PublicationReader(settings)
    inputs = {k:read(INPUTS)[k] for k in ('queue','local_report_review')}
    directory = read(V9)['directory']
    deps = dict(**inputs,directory=directory,engine=sha256(Path(__file__)),
                parser=sha256(Path(__file__).with_name('ml_complete_filings.py')))
    root = settings.reports/NAME/'target_originals'/fingerprint(deps)
    raw_root = settings.raw/'official_filings'/NAME/'matched_periodic_reports'
    def produce(out):
        with duckdb.connect(config=CONNECT) as con:
            bind_ref(con,reader,'days',reader.json(inputs['queue'])['outputs']['days'])
            bind_ref(con,reader,'review',reader.json(inputs['local_report_review'])['outputs']['original_audit'])
            target = con.execute("""SELECT DISTINCT d.security_id,d.report_period,a.doc_id FROM days d JOIN review a
                ON a.sid=d.security_id AND a.pub<d.trade_date::DATE WHERE a.status='no_cache_or_receipt'
                AND NOT a.offering AND d.cohort IN ('profit_revenue','revenue')""").fetchall()
            groups = {(sid,did,part) for sid,part,did in target}
            groups.update((sid,did,part.replace(year=part.year-1)) for sid,part,did in target)
            docs = reader.json(reader.json(directory)['outputs']['directory'])['documents']
            matched = {}
            for d in docs:
                end = quarter_end(d.get('quarter'))
                did = fingerprint([d['symbol'],d['announced_on'],d['url']])
                if ((d['symbol'],did,end) in groups and d['kind'] in ('report','corrected_report')
                        and d.get('offering')!='summary' and date_evidence(d)
                        and not any(t in d['title'] for t in ('摘要','正文','英文'))):
                    matched[did]=d
            cells,receipts=[],[]
            for did,d in sorted(matched.items()):
                rec = acquire(settings,reader,raw_root,d)
                receipts.append(dict(rec))
                if not rec.get('document'):
                    continue
                ref = rec['document']
                values,status,_ = parse_file(reader.file(ref),dict(d,sha256=ref['sha256']),[],alternate=True)
                receipts[-1]['parse_status']=status
                end = quarter_end(d['quarter'])
                for v in values:
                    term,part,side=v['term'],date.fromisoformat(v['part']),v['side']
                    if v.get('scope')!='consolidated' or term not in ('revenue','assets','parent_equity'):
                        continue
                    if v['period_basis']!=('ytd' if term=='revenue' else 'instant'):
                        continue
                    comparative = end.replace(year=end.year-1) if term=='revenue' else date(end.year-1,12,31)
                    if (side=='current' and part==end or side=='comparative' and part==comparative) and v.get('page'):
                        witness = '|'.join((ref['sha256']+'@'+str(v['page']),v['unit'],'consolidated',side,str(part),v['basis'],d['url']))
                        cells.append((d['symbol'],part,term,d['announced_on'],Decimal(v['amt']),end,did,ref['sha256'],d['url'],
                                      witness,rec['received'],'periodic'))
            public_rows(con,cells,'printed',CELL_SCHEMA)
            paths={'printed':out/'printed.parquet','receipts':out/'receipts.json'}
            save(con,'SELECT DISTINCT * FROM printed ORDER BY ALL',paths['printed'])
            json_new(paths['receipts'],receipts)
            return paths,dict(matches=len(matched),files=sum(bool(x.get('document')) for x in receipts),
                requests=sum(x['requests'] for x in receipts),bytes=sum(x['response_bytes'] for x in receipts),cells=len(cells))
    with exclusive_file_lock(settings.state/(NAME+'-matched-pdfs.lock')):
        checkpoint(settings,reader,root,deps,produce)
    return file_reference(settings,root/'manifest.json')
