"""Compare two actual stock sleeves and monthly board selection without fractional transactions."""
from __future__ import annotations

import argparse
from collections import deque
import csv
import gzip
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from sources import HERE, OLD, OUT, fingerprint, json_new, read_frame, read_json, sha256
from signals import Equities, Market, Watch, ranks
from basket import Band
from portfolio import ARMS, NAV, ORDERS, stable_order, venue
from run import WINDOWS, pins

RULES={'gem':'创业板十只','split':'两板各半','rotation':'两板强弱轮动'}


def five_ranks(frame):
    good=frame.loc[frame.eligible].sort_values(['avg_amount_20d_cny','security_id']); n=len(good)
    frac=np.arange(1,n+1)/max(n,1); pool=(frac>.01)&(frac<=.10)
    ids=good.security_id.to_numpy()[pool]; w=frac[pool]; keep=frozenset(good.security_id.loc[frac<=.15])
    bins=np.clip(np.floor((w-.01)/.018).astype(int),0,4)
    x=pd.DataFrame({'sid':ids,'bin':bins,'dist':np.abs(w-(.01+(bins+.5)*.018))}).sort_values(['bin','dist','sid'])
    x['place']=x.groupby('bin').cumcount()
    return {a:Watch.make(Band(tuple(x.sort_values(['place','bin']).sid) if a==0 else
                               tuple(sorted(ids,key=lambda sid:stable_order(sid,a))),keep)) for a in ARMS}


def books(phase):
    mode='minute' if phase=='recent' else 'day'; out=[]
    for rule in RULES:
        variants=[(100000,a,False) for a in ((0,) if rule=='rotation' else ARMS)]
        if phase!='early': variants+= [(30000,0,False),(30000,0,True),(100000,0,True)]
        for capital,arm,stress in variants:
            half=rule=='split'; sleeves=[]
            for board in (('main','gem') if half else (rule,)):
                acc=Equities('both',phase,rule,mode,capital//2 if half else capital,arm,stress)
                acc.slots=5 if half else 10
                acc.label=f'both/{phase}/{mode}/{rule}/{capital}/{acc.tag}/{arm}'
                sleeves.append((board,acc))
            out.append(sleeves)
    return out


def winner(tapes):
    if any(len(v)<121 for v in tapes.values()):return None
    a,b=(tapes[k][-1]/tapes[k][0] for k in ('main','gem'))
    return 'main' if a>=b else 'gem'


def replay(stage, paths):
    meta={l:[read_json(p) for p in files] for l,files in paths.items()}
    days=sorted(d for x in meta['daily'][0]['months'].values() for d in x['meta']['days']); nxt=dict(zip(days,days[1:]))
    wins={p:[d for d in days if lo<=d<=hi] for p,(lo,hi) in WINDOWS.items()}; active={d:[p for p,(lo,hi) in WINDOWS.items() if lo<=d<=hi] for d in days}
    drain={p:set(v[-10:]) for p,v in wins.items()}; portfolios={p:books(p) for p in wins}
    officials={k:Market() for k in ('main','gem')}; tapes={k:deque(maxlen=121) for k in officials}
    watch={}; refresh={}; prev={}; decisions=[]; empty=Watch.make(Band((),frozenset()))
    with (gzip.open(stage/'orders.csv.gz','wt',encoding='utf-8',newline='',compresslevel=3) as orders,
          gzip.open(stage/'nav.csv.gz','wt',encoding='utf-8',newline='',compresslevel=3) as nav):
        ow,nw=csv.writer(orders),csv.writer(nav);ow.writerow(ORDERS);nw.writerow(NAV)
        for month in meta['daily'][0]['months']:
            def parts(lane):
                return [read_frame(path.parent,m['months'][month]) for path,m in zip(paths[lane],meta[lane])]
            m,g=parts('daily'); dframe=pd.concat([m.assign(growth=False),g.assign(growth=True)],ignore_index=True)
            minutes={}
            if month in meta['minutes'][0]['months']:
                minutes=dict(tuple(pd.concat(parts('minutes')).groupby('trade_date',sort=False)))
            for day,f in dframe.groupby('trade_date',sort=True):
                seq=int(f.session.iloc[0]); tomorrow=nxt.get(day)
                if active[day]:
                    if 'recent' in active[day] and day not in minutes:raise ValueError('缺分钟 '+day)
                    bars=venue(f,minutes[day].drop(columns='trade_date') if day in minutes else None)
                    for p in active[day]:
                        bands,win=watch[p]
                        for sleeves in portfolios[p]:
                            for board,a in sleeves:
                                if a.rule=='rotation': selection=bands[win,'ten'][a.arm] if win else empty
                                elif a.rule=='gem': selection=bands['gem','ten'][a.arm]
                                else: selection=bands[board,'five'][a.arm]
                                a.step(day,seq,prev,bars,selection,refresh[p],day in drain[p],day==wins[p][-1])
                ret=(f.close/f.pre_close.where(f.pre_close.gt(0))-1).where(f.mark_ok&f.close.gt(0)&f.volume_shares.gt(0)&f.amount_cny.gt(0))
                board_frames={'main':f.loc[~f.growth],'gem':f.loc[f.growth]}
                for k,frame in board_frames.items():
                    mkt=officials[k];_,coverage=mkt.update(frame,ret.loc[frame.index].to_numpy(float),False)
                    if coverage>=.90: tapes[k].append(mkt.level)
                    else: tapes[k].clear()
                win=winner(tapes); cached=None
                for p in active.get(tomorrow,[]):
                    refresh[p]=tomorrow==wins[p][0] or tomorrow[:7]!=day[:7]
                    if refresh[p]:
                        if cached is None:
                            cached={(k,n):ranks(f0,'basket') if n=='ten' else five_ranks(f0) for k,f0 in board_frames.items() for n in ('ten','five')}
                        watch[p]=cached,win;decisions.append((p,day,tomorrow,win,*[(t[-1]/t[0]-1 if len(t)==121 else None) for t in tapes.values()]))
                prev={x.security_id:x for x in f[['security_id','close','avg_amount_20d_cny','eligible']].itertuples(index=False,name='Prior')}
            for grp in portfolios.values():
                for sleeves in grp:
                    stocks=[a for _,a in sleeves]
                    if len(stocks)==2:
                        for x,y in zip(stocks[0].nav,stocks[1].nav,strict=True):
                            if x[:2]!=y[:2]:raise ValueError('两子账户日期或组合编号不同')
                            nw.writerow((*x[:2],*(i+j for i,j in zip(x[2:],y[2:],strict=True))))
                    else:nw.writerows(stocks[0].nav)
                    for a in stocks: ow.writerows(a.orders);a.orders.clear();a.nav.clear()
            if month.endswith('-12'):print('板块账户已至',month,flush=True)
    pd.DataFrame(decisions,columns=['phase','signal','first_order','board','main120','gem120']).to_csv(stage/'choices.csv',index=False)


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--write',action='store_true',required=True);p.parse_args()
    paths=pins(); inp={l:[sha256(p) for p in v] for l,v in paths.items()}
    files=[HERE/f for f in ('run.py','signals.py','sources.py','rotation.py','rotation_protocol.md','protocol.md')]+[OLD/f for f in ('portfolio.py','basket.py','prepare.py','common.py')]
    inp['code']={f.relative_to(HERE.parent).as_posix():sha256(f) for f in files};v=fingerprint(inp)[:16];dest=OUT/v
    if not dest.exists():
        with TemporaryDirectory(dir=OUT) as tmp:
            stage=Path(tmp)/'release';stage.mkdir();replay(stage,paths)
            outputs={f.name:sha256(f) for f in stage.iterdir()}
            json_new(stage/'receipt.json',{'version':v,'inputs':inp,'outputs':outputs,'windows':WINDOWS});stage.rename(dest)
    rec=read_json(dest/'receipt.json')
    if rec['inputs']!=inp or any(sha256(dest/f)!=h for f,h in rec['outputs'].items()):raise ValueError('板块账户指纹无效')
    print(dest,flush=True)


if __name__=='__main__':main()
