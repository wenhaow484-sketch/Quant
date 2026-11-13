"""Direct capitalization for the documented 300114 -> 302132 identity only."""
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
from .bulk_month import fingerprint
from .bulk_month import read_reference
from .bulk_capacity import PRICE_METHODS,PLAIN_FIELDS
from .csmar_diagnostic_inputs import DiagnosticInputs
from .csmar_indicator_history import checkpoint
from .identity_alias import OLD, ALIAS, EFFECTIVE, OFFICIAL_SHA, read_resolution
from .lake import sha256
from .locking import exclusive_file_lock
from .market_month import file_reference
from .ml_complete_queue import NAME, CONNECT, read, bind_ref
from .ml_disclosure_queue import V7
from .published_experiments import PublicationReader,research_sources
from .reference_data import collect
from .style_cap_sources import request
from .style_cap_panel import read_direct
from .style_panel import save


def verify_market_overlap(settings,reader,ref,calendar):
    data=reader.json(ref)
    official=reader.json(data['official_evidence'])
    if (data['old_code']!=OLD or data['alias_code']!=ALIAS or data['effective_date']!=EFFECTIVE
            or not official['same_issuer'] or not official['share_carryover']
            or official['document']['sha256']!=OFFICIAL_SHA):
        raise ValueError('Different historical share identity')
    reader.file(official['document'])
    expected=calendar[(calendar.strftime('%Y-%m')==data['period']) & (calendar<pd.Timestamp(EFFECTIVE))]
    frames={}
    for pr in data['price_probes']:
        df,meta=read_reference(settings,pr)
        code,=meta['params']['symbol']
        cols=PLAIN_FIELDS if meta['method']==PRICE_METHODS[0] else ['close']
        dates=pd.to_datetime(df.date.astype(str),format='mixed')
        val=df.set_index(dates).sort_index()
        selected=val.loc[val.index.isin(expected),cols].astype(float)
        if not selected.index.equals(expected) or not np.isfinite(selected.to_numpy()).all():
            raise ValueError('Missing independent overlap prices')
        frames[meta['method'],code]=selected
    if not len(expected) or any(not frames[t,OLD].equals(frames[t,ALIAS]) for t in PRICE_METHODS):
        raise ValueError('Conflicting market alias')


def market(settings,pins):
    r=PublicationReader(settings)
    dependencies=dict(plan=pins['plan'],old_receipt=r.json(read(V7)['collection'])['market'],
                      official=OFFICIAL_SHA,engine=sha256(Path(__file__)))
    root=settings.reports/NAME/'market'/fingerprint(dependencies)
    def produce(out):
        with duckdb.connect(config=CONNECT) as c:
            bind_ref(c,r,'q',r.json(pins['plan'])['outputs']['needs'])
            keys=c.sql("SELECT DISTINCT stock_code,part FROM q WHERE term='market_cap' ORDER BY 1,2").fetchall()
            if not keys or any(symbol!=OLD for symbol,_ in keys):
                raise ValueError('Changed market-value recovery scope')
            dates={d for _,d in keys}
            resolution={};unverified={};calendar=None
            sources=[*settings.reports.glob('verified_identity_*alias*.json'),
                     *settings.reports.glob('identity_transition_resolution_*.json')]
            for p in sorted(sources):
                rec=read(p)
                month=rec.get('period')
                if month not in {str(d)[:7] for d in dates} or rec.get('official_evidence') is None:
                    continue
                ref=file_reference(settings,p)
                if month in resolution and resolution[month]!=ref:
                    raise ValueError('competing resolution')
                try:
                    read_resolution(settings,ref)
                except FileNotFoundError as exc:
                    unverified[month]=Path(exc.filename).name
                    if unverified[month] not in ('calendar_2023.json','calendar_2024.json'):
                        raise
                    if calendar is None:
                        calendar=DiagnosticInputs(settings,research_sources()['price_volume_v1']['comparison']).calendar
                    verify_market_overlap(settings,r,ref,calendar)
                resolution[month]=ref
            task=request('v9_alias_market_cap',[ALIAS],min(dates),max(dates))
            received=file_reference(settings,collect(settings,[task],max_attempts=2))
            raw=r.json(received);entries=[e for e in raw['results'] if e['status'] in ('OK','EMPTY')]
            read_direct(c,r,entries)
            output=out/'market.parquet'
            c.execute('CREATE TEMP TABLE bridge(code VARCHAR,day DATE,capital DOUBLE,batch VARCHAR,receipt VARCHAR,identity_sha VARCHAR,decision VARCHAR)')
            raw_days={str(d):(v,b) for d,v,b in c.sql('SELECT trade_date,direct_cap,batch_id FROM direct WHERE stock_code=?',params=[ALIAS]).fetchall()}
            old_raw=r.json(dependencies['old_receipt'])
            old_entries=[e for e in old_raw['results'] if e['status'] in ('OK','EMPTY')]
            c.execute('DROP TABLE direct');read_direct(c,r,old_entries)
            original=dict(c.sql('SELECT trade_date,direct_cap FROM direct WHERE stock_code=?',params=[OLD]).fetchall())
            records=[]
            for d in sorted(dates):
                matched=resolution.get(str(d)[:7]);v,batch=raw_days.get(str(d),(None,None))
                allowed=bool(matched and original.get(d)==0 and v is not None and v>0 and str(d)<EFFECTIVE)
                why='verified_direct_cap_alias' if allowed else ('no_verified_identity_for_day' if not matched else
                    'provider_request_unavailable' if not entries else 'alias_cap_absent_or_nonpositive')
                records.append((OLD,d,v if allowed else None,batch,received['sha256'],matched['sha256'] if matched else None,why))
            c.executemany('INSERT INTO bridge VALUES (?,?,?,?,?,?,?)',records)
            save(c,'FROM bridge ORDER BY day',output)
            return {'market':output,'receipt':r.file(received)},dict(keys=len(keys),accepted=sum(z[-1]=='verified_direct_cap_alias' for z in records),
                requests=raw.get('network_transfers'),status=[e['status'] for e in raw['results']],resolution=resolution,
                missing_inputs=unverified)
    with exclusive_file_lock(settings.state/(NAME+'-market.lock')):
        checkpoint(settings,r,root,dependencies,produce)
    return file_reference(settings,root/'manifest.json')
