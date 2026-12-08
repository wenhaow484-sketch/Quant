"""Long-only board-specific market regimes and cross-sectional ranking rules."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass

import numpy as np
import pandas as pd

from sources import OLD  # also resolves the frozen account engine
from basket import Band, BasketAccount, rank_basket
from portfolio import ARMS, stable_order

NAMES = {'basket':'低成交额十只', 'breadth':'市场宽度择时', 'channel':'市场突破择时',
         'quality':'质量价值低波', 'pullback':'上升趋势中的回调', 'breakout':'个股通道突破'}
TIMING = {'breadth','channel'}
FACTORS = {'quality','pullback','breakout'}


class StockChannel:
    def __init__(self):
        self.ids = pd.Index([], dtype='object')
        self.history = np.empty((55,0))
        self.active = np.zeros(0,dtype=bool)
        self.last = None

    def update(self, ids, returns, seq):
        if self.last is not None and seq != self.last + 1:
            raise ValueError('个股通道日历不连续')
        idx = self.ids.get_indexer(ids)
        if (idx < 0).any():
            self.ids = self.ids.append(pd.Index(ids[idx < 0]))
            idx = self.ids.get_indexer(ids)
            if len(self.ids) > self.history.shape[1]:
                extra = 512 * ((len(self.ids) - self.history.shape[1] + 511) // 512)
                self.history = np.pad(self.history, ((0,0),(0,extra)), constant_values=np.nan)
                self.active = np.pad(self.active, (0,extra))
        prev = self.history[(seq-1)%55]
        current = np.full(len(self.active), np.nan)
        current[idx] = np.nan_to_num(prev[idx],nan=0.) + np.log1p(returns)
        highest = self.history.max(axis=0)
        lowest = self.history[(np.arange(seq-20,seq)%55)].min(axis=0)
        self.active = np.isfinite(current) & ((self.active & np.isfinite(prev) & ~(current < lowest)) | (current > highest))
        self.history[seq%55] = current
        self.last = seq
        return self.active[idx]


class Market:
    def __init__(self):
        self.previous = pd.Index([], dtype='object')
        self.history = deque(maxlen=55)
        self.level = 1.
        self.channel = self.breadth = False

    def update(self, frame, returns, weekly):
        coverage = np.nan
        if len(self.previous):
            r = pd.Series(returns, index=frame.security_id).reindex(self.previous)
            coverage = float(r.notna().mean())
            if coverage >= .90 and len(r) >= 20:
                self.level *= 1 + r.fillna(0).mean()
                if len(self.history) == 55 and self.level > max(self.history):
                    self.channel = True
                elif len(self.history) >= 20 and self.level < min(list(self.history)[-20:]):
                    self.channel = False
                self.history.append(self.level)
            else:
                self.history.clear(); self.channel = False
        eligible = frame.loc[frame.eligible]
        values = eligible.r120.dropna()
        fraction = float(values.gt(0).mean()) if len(values) >= 20 else np.nan
        if weekly:
            if not np.isfinite(fraction) or fraction <= .45:
                self.breadth = False
            elif fraction >= .55:
                self.breadth = True
        self.previous = pd.Index(eligible.security_id)
        return fraction, coverage


def factor_scores(f, rule):
    x = f.loc[f.eligible].set_index('security_id').sort_index()
    if rule == 'quality':
        x = x.loc[x['size'].gt(x['size'].quantile(.10)) & x.avg_amount_20d_cny.ge(5e6)
                  & x.ep.gt(0) & x.bp.gt(0)].dropna(subset=['vol60'])
        return (x.ep.rank(pct=True) + (x.ep/x.bp).rank(pct=True) + (-x.vol60).rank(pct=True)) / 3
    x = x.loc[x.avg_amount_20d_cny.ge(20e6) & x.vol60.gt(0)].dropna(subset=['r120','r20'])
    if rule == 'pullback':
        x = x.loc[(x.r120-x.r20).gt(0) & x.r20.lt(0)]
        return (((x.r120-x.r20)/x.vol60).rank(pct=True) + (-x.r20).rank(pct=True)) / 2
    if rule == 'breakout':
        x = x.loc[x.trend]
        return x.r120 / x.vol60
    raise ValueError(rule)


def ranked_band(ids, keep_all=False):
    n = len(ids)
    if not n:
        return Band((),frozenset())
    count = max(1,int(np.ceil(n*.10)))
    cuts = np.array_split(np.arange(count),min(10,count))
    groups = [sorted(c.tolist(), key=lambda i:(abs(i-(c[0]+c[-1])/2),i)) for c in cuts]
    chosen = tuple(ids[g[i]] for i in range(max(map(len,groups))) for g in groups if i < len(g))
    retain = ids if keep_all else ids[:max(count,int(np.ceil(n*.20)))]
    return Band(chosen,frozenset(retain))


@dataclass
class Watch:
    band: Band
    order: dict

    @classmethod
    def make(cls, band):
        return cls(band,{sid:i for i,sid in enumerate(band.entries)})


def ranks(f, rule, score=None):
    if rule == 'basket':
        bands = rank_basket(f, 'basket')
    else:
        score = factor_scores(f,rule) if score is None else score
        codes = score.sort_values(ascending=False, kind='stable').index.tolist()
        keep = rule == 'breakout'
        bands = {0:ranked_band(codes,keep), **{s:ranked_band(sorted(codes,key=lambda x:stable_order(x,s)),keep) for s in ARMS[1:]}}
    return {arm:Watch.make(band) for arm,band in bands.items()}


class Equities(BasketAccount):
    def __init__(self,scope,phase,rule,mode,capital,arm=0,stress=False):
        super().__init__(phase,rule,mode,capital,arm,stress)
        self.slots = 10; self.scope = scope
        self.label = scope+'/'+self.label
        self.in_market = True

    def plan(self, previous, watch, refresh, drain):
        if self.rule == 'breakout':
            for sid,p in self.hold.items():
                if sid not in previous or not previous[sid].trend:
                    p.exiting = True
        b = watch.band
        if len(self.hold) == self.slots:
            selected = sorted((sid for sid in self.hold if sid in watch.order), key=watch.order.__getitem__)
            b = Band(selected, b.keep)
        return super().plan(previous,b,refresh,drain or not self.in_market)
