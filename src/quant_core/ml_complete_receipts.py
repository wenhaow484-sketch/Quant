"""Read-only, URL-deduplicated V9 request accounting. No security-level data leaves the warehouse."""
from collections import Counter
from pathlib import Path

from .bulk_month import fingerprint
from .csmar_indicator_history import checkpoint
from .lake import json_new, sha256
from .market_month import file_reference
from .ml_complete_queue import NAME, read
from .published_experiments import PublicationReader


def request_totals(settings,pins,*,acquisitions=None):
    reader=PublicationReader(settings)
    directory=reader.json(pins['directory'])
    docs=settings.raw/'official_filings'/NAME/'documents'
    counts=Counter()
    known_urls=set()
    requested=set()
    attributed_downloads=set()
    for path in docs.glob('*/receipts/*/*.json'):
        record=read(path)
        if record.get('document'):known_urls.add(record['url'])
        if record.get('requests'):
            requested.add(record['url'])
            if acquisitions is not None:acquisitions.append(file_reference(settings,path))
        counts['pdf_http']+=record.get('requests',0)
        counts['pdf_response_bytes']+=record.get('bytes',0)
        doc=record.get('document') or {}
        if record.get('requests') and doc.get('sha256'):
            attributed_downloads.add((path.stem,doc['sha256'],record.get('received')))
    # On interruption after the URL sidecar and before parsing, HTTP counts live only there.
    for path in (docs.parent/'pdf_by_url').glob('*/*.json'):
        x=read(path)
        if x.get('document'):known_urls.add(x['url'])
        if 'requests' not in x:continue
        if x['requests']:requested.add(x['url'])
        k=path.stem
        acquisition=(k,(x.get('document') or {}).get('sha256'),x.get('received'))
        if acquisition not in attributed_downloads:
            counts['pdf_http']+=x['requests']
            counts['pdf_response_bytes']+=x['bytes']
            if acquisitions is not None and x['requests']:acquisitions.append(file_reference(settings,path))
    counts['referenced_original_urls']=len(known_urls)
    counts['requested_urls']=len(requested)
    stats=directory['statistics']
    market=reader.json(pins['market'])['statistics']
    panda_events=list(market.get('requests',[]))
    if 'market_acquisition' in pins:
        acquisition=reader.json(pins['market_acquisition'])
        actual_batches={(b['record']['batch_id'],b['record']['manifest_sha256']) for b in acquisition['results'] if b.get('record')}
        market_receipt=reader.json(reader.json(pins['market'])['outputs']['receipt'])
        selected={(b['record']['batch_id'],b['record']['manifest_sha256']) for b in market_receipt['results'] if b.get('record')}
        if actual_batches!=selected or not selected:
            raise ValueError('市值初次下载与缓存重放批次不一致')
        by_id={x['request_id']:x for x in panda_events+acquisition['network_transfers']}
        panda_events=list(by_id.values())
    counts.update(directory_http=stats['requests']+stats.get('original_requests',0),
        panda_http=len(panda_events),panda_business=sum(x['kind']=='business' for x in panda_events))
    if 'old_value_targets' in pins:
        additional=reader.json(pins['old_value_targets'])
        counts['old_value_directory_http']=sum(x['attempts'] for x in additional['requests'])
        counts['directory_http']+=counts['old_value_directory_http']
    return dict(counts)


def freeze_requests(settings,pins):
    """Freeze the campaign's accounting before later cache reads or separate acquisitions."""
    reader=PublicationReader(settings)
    deps={k:pins[k] for k in ('filings','directory','market','old_value_targets','market_acquisition') if k in pins}
    deps['engine']=sha256(Path(__file__))
    folder=settings.reports/NAME/'request_counts'/fingerprint(deps)
    def produce(out):
        receipts=[]
        totals=request_totals(settings,pins,acquisitions=receipts)
        path=out/'network_receipts.json'
        json_new(path,sorted(receipts,key=lambda x:x['path']))
        return {'network_receipts':path},totals
    checkpoint(settings,reader,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')
