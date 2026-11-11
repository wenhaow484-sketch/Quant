"""直接市值的请求清单。证券范围和交易日均取自冻结 V1，复用受控 Raw 采集。"""
from datetime import date, timedelta
from itertools import batched
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .reference_data import collect
from .style_review import StyleReview

PROTOCOL = PROJECT_ROOT / 'config/style_cap_v2.json'


def import_public(settings, directory):
    policy=read(PROJECT_ROOT/'config/style_cap_events_v2.json')
    documents=[v for v in policy['registrations'] if v['source']=='V2_public']+[policy['extra_public_document']]
    deps={v['public_output']:v['pdf_sha256'] for v in documents}
    root=settings.reports/'style_direct_cap_v2'/'public_filings'/fingerprint(deps)
    reader=StyleReview(settings).r
    def produce(out):
        files={}
        for key,expected in deps.items():
            src=Path(directory)/(key+'.pdf')
            if sha256(src)!=expected: raise ValueError('unexpected issuer filing: '+key)
            files[key]=out/(key+'.pdf')
            files[key].write_bytes(src.read_bytes())
        return files,dict(public_documents=len(files))
    with exclusive_file_lock(settings.state/'cap-public-filings-v2.lock'):
        checkpoint(settings,reader,root,deps,produce)
    return file_reference(settings,root/'manifest.json')


def request(name, codes, start, end):
    return dict(id=name,method='get_factor',params=dict(symbol=sorted(set(codes)),start_date=str(start),
                end_date=str(end),type='stock',factors=['market_cap']))


def market_tasks(view, phase):
    protocol=read(PROTOCOL)
    if phase=='probe':
        sample=view.results('market','packages')
        result=[]
        for day,part in sample.groupby('day',sort=True):
            d=date.fromisoformat(day)
            result.append(request('sample_'+day,part.stock_code,d-timedelta(days=7),d+timedelta(days=7)))
        for case in protocol['events']:
            result.append(request(case['id'],[case['code']],case['start'],case['end']))
        result.append(request('repeat_80',protocol['repeat_codes'],'2023-06-01','2023-06-30'))
        return result
    if phase!='monthly':
        raise ValueError('unknown collection phase')
    result=[]
    with duckdb.connect() as con:
        for m in sorted(view.panel['months']):
            path=view.r.file(view.month(m)['raw_characteristics'])
            records=con.execute('SELECT stock_code,min(trade_date)::DATE,max(trade_date)::DATE FROM read_parquet(?) GROUP BY 1 ORDER BY 1',[str(path)]).fetchall()
            for i,group in enumerate(batched(records,protocol['batch_symbols'])):
                result.append(request(f'{m}_{i:02d}',[r[0] for r in group],min(r[1] for r in group),max(r[2] for r in group)))
    return result


def fetch(settings,phase,*,allow_http=False):
    view=StyleReview(settings)
    tasks=market_tasks(view,phase)
    return collect(settings,tasks,allow_http=allow_http,max_attempts=2,
                   progress=lambda line: print(line,flush=True) if phase=='probe' or 'ERROR' in line or
                   int(line.split('/')[0])%40==0 else None)
