"""按已公开的股份登记、明确注销日或已披露的股份快照划定连续核验区间。"""
from datetime import date,timedelta
import hashlib
from pathlib import Path

import duckdb

from .bulk_month import fingerprint
from .config import PROJECT_ROOT
from .csmar_financial import read
from .csmar_indicator_history import checkpoint
from .lake import json_new, sha256
from .market_month import file_reference
from .style_coverage_filings import NAME
from .style_coverage_sources import bind

EVENTS = PROJECT_ROOT/'config/style_coverage_events_v3.json'


def share_hash(value):
    if value is None or value<=0 or value!=int(value):
        return None
    return hashlib.sha256(str(int(value)).encode('ascii')).hexdigest()


def event_window(rows,case):
    basis=date.fromisoformat(case['basis'])
    start=max(basis,date.fromisoformat(case['public_day'])+timedelta(days=1))
    good=[]
    before=any(d<basis and share_hash(a)==case['before'] for d,a,total in rows) if case['before'] else None
    for d,a,total in rows:
        if d<start:
            continue
        ok=share_hash(a)==case['after'] and (case['kind']=='A_only_rights' or a==total)
        if ok:
            good.append((d,a))
        elif good or d>start+timedelta(days=14):
            break
    return good,before


def build_events(settings,v,cap):
    r=v.r
    deps=dict(panel=cap['panel'],market=v.pins['market'],events=sha256(EVENTS),engine=sha256(Path(__file__)))
    folder=settings.reports/NAME/'capital_events'/fingerprint(deps)
    def produce(out):
        policy=read(EVENTS)
        cases=policy['events']
        local=settings.reports/NAME/'targeted_directory'
        audit=[]
        with duckdb.connect(config={'threads':2}) as con:
            bind(con,'base',[r.file(r.json(ref)['outputs']['characteristics'])
                             for ref in r.json(cap['panel'])['months'].values()])
            for item in cases+policy['reviewed_holds']:
                if 'url' in item:
                    pdf=local/(item['source']+'.pdf')
                    receipt=read(pdf.with_suffix('.receipt.json'))
                    if receipt['url']!=item['url'] or receipt['sha256']!=item['sha256']:
                        raise ValueError('public receipt mismatch')
                else:
                    pdf=v.output('market',item['source'])
                if sha256(pdf)!=item['sha256']:
                    raise ValueError('different registration document')
                if 'after' not in item:
                    audit.append(dict(**item,admitted=False))
                    continue
                rows=con.execute("""SELECT trade_date::DATE,total_a_shares,total_shares FROM base
                    WHERE stock_code=? AND security_id=stock_code AND trade_date::DATE>=?::DATE-100
                    ORDER BY trade_date""",[item['code'],item['basis']]).fetchall()
                good,before=event_window(rows,item)
                ok=bool(good) and (before is not False or item['kind']=='A_only_rights')
                audit.append(dict(**item,admitted=ok,prior_state_observed=before,
                                  valid_from=str(good[0][0]) if ok else None,valid_through=str(good[-1][0]) if ok else None,
                                  shares_a=good[0][1] if ok else None,sessions=len(good) if ok else 0,
                                  previous_observations=[(str(d),a,t) for d,a,t in rows if
                                      abs((d-date.fromisoformat(item['basis'])).days)<=5]))
        path=out/'intervals.json'
        json_new(path,audit)
        return dict(intervals=path),dict(admitted=sum(x['admitted'] for x in audit))
    checkpoint(settings,r,folder,deps,produce)
    return file_reference(settings,folder/'manifest.json')
