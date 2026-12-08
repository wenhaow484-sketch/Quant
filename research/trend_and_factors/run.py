"""Daily signal clock and matched accounts for main board and main board plus ChiNext."""
from __future__ import annotations

import argparse
import csv
from datetime import date
import gzip
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from sources import BASE, CACHE, HERE, OLD, OUT, fingerprint, json_new, original, read_frame, read_json, sha256
from signals import FACTORS, NAMES, TIMING, Equities, Market, StockChannel, factor_scores, ranks
from common import FIRST, LAST, RECENT
from portfolio import ARMS, NAV, ORDERS, venue
from quant_core.research_stats import neutralize_cross_section

WINDOWS = {'early':('2013-01-04','2020-12-31'), 'long':(FIRST,LAST), 'recent':(RECENT,LAST)}
SCOPES = ('main','both')


def accounts(scope, phase):
    mode = 'minute' if phase == 'recent' else 'day'
    out = []
    for rule in NAMES:
        if phase == 'early' and rule == 'quality':
            continue
        for arm in ((0,) if rule in TIMING else ARMS):
            out.append(Equities(scope,phase,rule,mode,100000,arm))
        if phase != 'early':
            out.extend(Equities(scope,phase,rule,mode,cap,stress=st) for cap,st in ((30000,False),(100000,True),(30000,True)))
    return out


def pins():
    paths = {}
    for lane in ('daily','minutes'):
        base, _ = original(lane)
        others = [p for p in CACHE.glob(lane+'-*/manifest.json') if read_json(p)['inputs']['code']['sources.py'] == sha256(HERE/'sources.py')]
        if len(others) != 1:
            raise ValueError('需要一个已核对的创业板 '+lane+' 清单')
        paths[lane] = base,others[0]
    return paths


class IC:
    def __init__(self):
        self.wait = {}; self.rows = []

    def record(self, scope, rule, frame, score, seq, day):
        if len(score) < 20:
            return
        size = frame.set_index('security_id')['size'].reindex(score.index).rename('size').to_frame()
        resid = neutralize_cross_section(score.rank(pct=True),size.rank(pct=True))
        self.wait.setdefault(seq+20,[]).append((scope,rule,day,pd.concat([score.rename('score'),resid.rename('resid')],axis=1)))

    def measure(self, f, seq, day):
        label = f.set_index('security_id').r20.rename('fwd')
        for scope,rule,sig,known in self.wait.pop(seq,[]):
            joined = known.join(label).dropna(subset=['score','fwd']); res = joined.dropna()
            def cor(frame,col):
                if len(frame) < 20 or frame[col].nunique() < 2 or frame.fwd.nunique() < 2:
                    return np.nan
                return frame[col].rank().corr(frame.fwd.rank())
            self.rows.append((scope,rule,sig,day,len(known),len(joined),len(res),cor(joined,'score'),cor(res,'resid')))


def run(stage, paths):
    ma, ge = {l:read_json(p[0]) for l,p in paths.items()}, {l:read_json(p[1]) for l,p in paths.items()}
    for l in ma:
        if ma[l]['months'].keys() != ge[l]['months'].keys() or ge[l]['months_hash'] != fingerprint(ge[l]['months']):
            raise ValueError('新旧市场分区覆盖不一致')
    days = sorted(d for part in ma['daily']['months'].values() for d in part['meta']['days'])
    tomorrow = dict(zip(days,days[1:])); weeks = {d:date.fromisoformat(d).isocalendar()[:2] for d in days}
    windows = {p:[d for d in days if start<=d<=end] for p,(start,end) in WINDOWS.items()}
    if any(days0[0] != WINDOWS[p][0] or days0[-1] != WINDOWS[p][1] for p,days0 in windows.items()) or len(windows['recent']) != 525:
        raise ValueError('核对日期边界失败')
    periods = {d:[p for p,(a,b) in WINDOWS.items() if a<=d<=b] for d in days}
    drains = {p:set(x[-10:]) for p,x in windows.items()}
    books = {(s,p):accounts(s,p) for s in SCOPES for p in WINDOWS}; watches = {k:{} for k in books}
    previous = {}; updates = {}; markets = {s:Market() for s in SCOPES}; ic = IC(); stock = StockChannel()
    horizons = []; market_rows = []; counts = dict(main=0,growth=0,minute_main=0,minute_growth=0)
    with (gzip.open(stage/'nav.csv.gz','wt',encoding='utf-8',newline='',compresslevel=3) as nf,
          gzip.open(stage/'orders.csv.gz','wt',encoding='utf-8',newline='',compresslevel=3) as of):
        nw, ow = csv.writer(nf),csv.writer(of); nw.writerow(NAV); ow.writerow(ORDERS)
        for month, mainref in ma['daily']['months'].items():
            a = read_frame(paths['daily'][0].parent,mainref); g = read_frame(paths['daily'][1].parent,ge['daily']['months'][month]); nmain = len(a)
            fmonth = pd.concat([a.assign(growth=False),g.assign(growth=True)],ignore_index=True)
            if fmonth.duplicated(['trade_date','security_id']).any():
                raise ValueError('两板身份重叠 '+month)
            counts['main'] += nmain; counts['growth'] += len(g)
            mdates = {}
            if month in ma['minutes']['months']:
                m = [read_frame(p.parent,doc['minutes']['months'][month]) for p,doc in zip(paths['minutes'],(ma,ge))]
                counts['minute_main'] += len(m[0]); counts['minute_growth'] += len(m[1])
                mdates = dict(tuple(pd.concat(m,ignore_index=True).groupby('trade_date',sort=False)))
            for day, df in fmonth.groupby('trade_date',sort=True):
                seq = int(df.session.iloc[0]); nxt = tomorrow.get(day); active = periods[day]
                if active:
                    if 'recent' in active and day not in mdates:
                        raise ValueError('缺少分钟分区 '+day)
                    mm = mdates[day].drop(columns='trade_date') if day in mdates else None
                    bars = venue(df,mm)
                    for scope in SCOPES:
                        mkt = markets[scope]
                        for phase in active:
                            for acc in books[scope,phase]:
                                acc.in_market = mkt.breadth if acc.rule=='breadth' else mkt.channel if acc.rule=='channel' else True
                                acc.step(day,seq,previous,bars,watches[scope,phase][acc.rule][acc.arm],
                                         updates[scope,phase,acc.rule],day in drains[phase],day==windows[phase][-1])
                r = (df.close / df.pre_close.where(df.pre_close.gt(0)) - 1).where(df.mark_ok & df.close.gt(0)
                          & df.volume_shares.gt(0) & df.amount_cny.gt(0)).to_numpy(float)
                df = df.assign(trend=stock.update(df.security_id.to_numpy(),r,seq))
                ic.measure(df,seq,day)
                bool_main = (~df.growth).to_numpy(); next_active = periods.get(nxt,[])
                week = nxt is not None and weeks[day]!=weeks[nxt]; month_end = nxt is not None and day[:7]!=nxt[:7]
                prevcols = ['security_id','close','avg_amount_20d_cny','eligible','trend']
                previous = {v.security_id:v for v in df[prevcols].itertuples(index=False,name='Known')}
                for scope in SCOPES:
                    frame, returns = (df.loc[bool_main],r[bool_main]) if scope=='main' else (df,r)
                    mkt = markets[scope]; frac,cov = mkt.update(frame,returns,week)
                    good = frame.loc[frame.eligible]
                    market_rows.append((scope,day,len(frame),len(good),int(good.growth.sum()),frac,cov,mkt.level,mkt.breadth,mkt.channel))
                    saved = {}; scores = {}
                    for phase in next_active:
                        fresh = nxt == windows[phase][0]
                        for rule in NAMES:
                            if phase=='early' and rule=='quality':
                                continue
                            rebalance = fresh or (week if rule=='breakout' else month_end)
                            updates[scope,phase,rule] = rebalance
                            if not rebalance:
                                continue
                            key = 'basket' if rule in TIMING else rule
                            if key not in saved:
                                if key in FACTORS:
                                    scores[key] = factor_scores(frame,key)
                                    if FIRST<=nxt<=LAST and (week if key=='breakout' else month_end):
                                        ic.record(scope,key,frame,scores[key],seq,day)
                                saved[key] = ranks(frame,key,scores.get(key))
                            watches[scope,phase][rule] = saved[key]
            for grp in books.values():
                for acc in grp:
                    nw.writerows(acc.nav); ow.writerows(acc.orders); acc.nav.clear(); acc.orders.clear()
            if month.endswith('-12'):
                print('已回放至',month,flush=True)
    pd.DataFrame(market_rows,columns=['scope','date','rows','eligible','growth_eligible','up120_frac','coverage','market_level','breadth','channel']).to_csv(stage/'market.csv.gz',index=False)
    pd.DataFrame(ic.rows,columns=['scope','rule','signal_date','end','candidates','labeled','neutral_n','raw_ic','neutral_ic']).to_csv(stage/'ic.csv',index=False)
    for scope in SCOPES:
        for p,w in windows.items():
            horizons.append({'scope':scope,'phase':p,'first':w[0],'last':w[-1],'days':len(w),'accounts':len(books[scope,p])})
    return horizons, counts


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--write',action='store_true',required=True);p.parse_args()
    paths = pins(); inputs={k:[sha256(x) for x in v] for k,v in paths.items()}
    inputs['prior_basket']=sha256(BASE/'receipt.json')
    files = [HERE/f for f in ('protocol.md','sources.py','signals.py','run.py')] + [OLD/f for f in ('portfolio.py','basket.py','common.py','prepare.py')]
    inputs['code']={f.relative_to(HERE.parent).as_posix():sha256(f) for f in files}
    version = fingerprint(inputs)[:16]; OUT.mkdir(parents=True,exist_ok=True); dest=OUT/version
    if not dest.exists():
        with TemporaryDirectory(dir=OUT) as tmp:
            stage=Path(tmp)/'release';stage.mkdir(); windows,counts=run(stage,paths)
            outputs={f.name:sha256(f) for f in stage.iterdir() if f.is_file()}
            json_new(stage/'receipt.json',{'version':version,'inputs':inputs,'windows':windows,'rows':counts,'outputs':outputs});stage.rename(dest)
    doc=read_json(dest/'receipt.json')
    if doc['inputs']!=inputs or any(sha256(dest/f)!=h for f,h in doc['outputs'].items()):
        raise ValueError('冻结回测结果不一致')
    print(dest,flush=True)


if __name__=='__main__':
    main()
