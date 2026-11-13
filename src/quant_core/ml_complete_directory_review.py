"""Replay the nine incomplete directory windows by issuer; reuse original public catalog pages."""
from calendar import monthrange
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .lake import json_new, sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_index import DIRECTORY, LIST, TYPES, PublicDirectory, normalize
from .ml_complete_queue import NAME, read
from .ml_disclosure_directory import page_record
from .ml_disclosure_queue import RELEASE as V8
from .published_experiments import PublicationReader


def review_directory(settings, pins):
    reader = PublicationReader(settings)
    original = pins.get('directory_review_first',pins.get('directory_base', pins['directory']))
    parent = reader.json(original)
    listing = reader.json(parent['outputs']['directory'])
    prior = reader.json(reader.json(read(V8)['directory'])['outputs']['directory'])
    dependencies = dict(original=original, offers=read(V8)['directory'], engine=sha256(Path(__file__)))
    root = settings.raw / 'official_filings' / NAME / 'directory_review' / fingerprint(dependencies)

    def produce(out):
        http = PublicDirectory(root / 'pages')
        logs, failures = [], []
        documents = {(x['symbol'], x['announcement_id']): x for x in listing['documents']}
        ids = defaultdict(set)
        base = reader.json(pins.get('directory_base',original))
        old = reader.json(base['outputs']['receipts'])
        for x in old:
            request = x['request']
            if request['url'] == LIST and x['reference']:
                stock_list = reader.json(x['reference']).get('body', {}).get('stockList', [])
                for v in stock_list:
                    ids[v['code']].add(v['orgId'])
            elif request['url'] == DIRECTORY:
                for entry in request['params']['stock'].split(';'):
                    code, org = entry.split(',')
                    ids[code].add(org)
        for fail in listing['failures']:
            for code in fail['codes']:
                if not fail.get('lo') or len(ids[code]) != 1:
                    failures.append(dict(fail, codes=[code]))
                    continue
                org, = ids[code]
                lo, hi = date.fromisoformat(fail['lo']), date.fromisoformat(fail['hi'])
                for month in range(lo.month, hi.month+1):
                    start = date(lo.year, month, 1)
                    end = min(date(lo.year, month, monthrange(lo.year, month)[1]), hi)
                    fields = dict(column='sse', tabName='fulltext', isHLtitle='false', stock=code+','+org,
                                  category=TYPES, seDate=f'{start}~{end}', pageSize=30)
                    page, total, seen, problem = 1, None, set(), None
                    while True:
                        request = dict(fields, pageNum=page)
                        rec = http.fetch(DIRECTORY, request)
                        path = http.root / (fingerprint(dict(url=DIRECTORY, params=request))+'.json')
                        logs.append(dict(request=request, requests=rec.get('attempts', 0), bytes=rec.get('bytes', 0),
                                         error=rec.get('error'), reference=file_reference(settings,path) if path.is_file() else None))
                        if rec.get('error'):
                            problem = rec['error']
                            break
                        body = rec['body']
                        n = int(body['totalAnnouncement'])
                        rows = body.get('announcements') or []
                        if (total is not None and total != n) or any(row['secCode'] != code for row in rows):
                            problem = 'directory_count_or_symbol_conflict'
                            break
                        total = n
                        for row in rows:
                            seen.add(str(row['announcementId']))
                            obj = normalize(row)
                            if obj and str(start) <= obj['announced_on'] <= str(end):
                                documents[obj['symbol'],obj['announcement_id']] = dict(obj,received_at=rec['received_at'])
                        if len(seen) == n:
                            break
                        if not rows or page*30 >= n:
                            problem = 'incomplete_single_issuer_page'
                            break
                        page += 1
                    if problem:
                        failures.append(dict(codes=[code],lo=str(start),hi=str(end),page=page,error=problem))
            print('Reconciled directory window', fail.get('lo'), flush=True)
        # The V8 national prospectus index contains additional issuer dates outside V8's term filter.
        for ref in prior['pages']:
            p = reader.json(ref)
            for row in p['rows']:
                d = page_record(row)
                if d:
                    documents[d['symbol'],d['id']] = dict(symbol=d['symbol'],announced_on=d['pub'],title=d['title'],
                        quarter=None,kind='offering',offering=d['kind'],announcement_id=d['id'],
                        url=d['url'],received_at=p['received_at'])
        binary, ledger = out/'directory.json', out/'receipts.json'
        json_new(binary,dict(documents=list(documents.values()),failures=failures))
        json_new(ledger,logs)
        return dict(directory=binary,receipts=ledger), dict(documents=len(documents),failed_queries=len(failures),
            original_requests=parent['statistics']['requests']+parent['statistics'].get('original_requests',0),requests=sum(x['requests'] for x in logs),
            bytes=sum(x['bytes'] for x in logs))
    with exclusive_file_lock(settings.state/(NAME+'-directory-review.lock')):
        checkpoint(settings,reader,root,dependencies,produce)
    return file_reference(settings,root/'manifest.json')
