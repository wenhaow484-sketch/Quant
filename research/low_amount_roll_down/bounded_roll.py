"""Accumulate at most four positions over successive auctions in a bounded low-amount list."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from morning_roll import BAR_COLS, CACHE, HERE, INITIAL, INPUT_SHA, KIND, OPEN_RULE, PROJECT_ROOT, RELEASE_SHA
from morning_roll import Account, PublicationReader, fingerprint, listing_evidence, load_settings, positive, prepare, sha256, stream
from account import Position
from quant_core.research_stats import causal_capacity_limit


@dataclass(frozen=True)
class Policy:
    name: str
    depth: int
    minimum: float = 5_000
    accumulate: bool = True
    stress: bool = False


POLICIES=(Policy("top4",4,0,False), Policy("top20",20), Policy("top50",50), Policy("top50_once",50,5_000,False),
          Policy("top50_lot",50,0), Policy("top50_stress",50,stress=True), Policy("top50_lot_stress",50,0,stress=True))
START="2021-02-02"


@dataclass(frozen=True)
class BuyOrder:
    sid: str
    rank: int
    limit: float
    reference: float
    shares: int
    adding: bool


class StagedAccount(Account):
    def __init__(self, policy):
        super().__init__(OPEN_RULE, stress=policy.stress, audit=True)
        self.policy=policy
        self.pending=set()
        self.last_purchase={}
        self.entitlement_reference=0.

    def make_orders(self, shortlist):
        free=self.cash
        slots=4-len(self.positions)
        target=self.equity/4
        orders=[]
        for row in shortlist.itertuples():
            sid=row.Index
            held=self.positions.get(sid)
            if sid in self.pending or (held is not None and not self.policy.accumulate) or (held is None and slots==0):
                continue
            limit=math.floor(row.close*1.03*100+1e-8)/100
            room=target-(held.shares*held.last_mark if held else 0.)
            forecast=causal_capacity_limit(row.avg_amount_20d_cny,row.avg_auction_20d_cny,
                                           daily_cap_rate=.001,auction_cap_rate=self.participation)
            if held is None and forecast<self.policy.minimum:
                continue
            # Reserve each order at its limit, including a cash allowance for all fees and impact.
            budget=min(forecast,room,free,5_000.)
            count=math.floor(max(0.,budget-5.)/1.004/limit/100)*100 if limit>0 else 0
            if count==0:
                continue
            orders.append(BuyOrder(sid,int(row.raw_rank),limit,row.close,count,held is not None))
            free-=count*limit*1.004+5.
            slots-=int(held is None)
        return orders

    def fill_order(self, order, bar, day, seq):
        status="unavailable"
        shares=0
        fee=slip=gross=0.
        price=volume=np.nan
        if bar is not None and not bar.is_st and positive(bar.limit_up) and positive(bar.pre_close):
            price,volume=bar.auction_price,bar.auction_volume_shares
            cap=min(order.limit,bar.limit_up)
            if abs(bar.pre_close-order.reference)>=.005:
                status="reference_changed"
            elif not positive(price) or not positive(volume):
                status="no_verified_trade"
            elif price>=cap-.005:
                status="limit_not_crossed"
            else:
                shares=min(order.shares,math.floor(volume*self.participation/100)*100)
                if shares:
                    gross=shares*price
                    fee,slip=self.costs(gross,False,day,shares/volume)
                    if price+slip/shares>cap+1e-8:
                        shares=0
                        fee=slip=gross=0.
                        status="impact_exceeds_limit"
                    else:
                        self.cash-=gross+fee+slip
                        if order.adding:
                            self.positions[order.sid].shares+=shares
                        else:
                            self.positions[order.sid]=Position(shares,seq+1,day,price,seq)
                        self.last_purchase[order.sid]=day
                        status="filled" if shares==order.shares else "partial"
                else:
                    status="capacity_below_lot"
        self.trace(day,"buy",order.sid,status,shares=shares,ordered=order.shares,raw_rank=order.rank,adding=order.adding,
                   price=price,market_shares=volume,participation=shares/volume if shares else 0.,fee=fee,slippage=slip)

    def day(self, day, seq, prior, bars, drain, terminal):
        shortlist=prior.head(self.policy.depth)
        before=set(self.positions)
        self.pending.update(s for s in before if drain or s not in shortlist.index)
        # All order sizes and available slots are locked before any opening prints or sales are read.
        planned=[] if drain else self.make_orders(shortlist)
        for sid in sorted(before):
            p=self.positions[sid]
            bar=bars.get(sid)
            if bar is not None and p.last_session==seq-1 and positive(bar.pre_close) and p.last_mark-bar.pre_close>=.005:
                self.entitlement_reference+=p.shares*(p.last_mark-bar.pre_close)
            self.corporate_action(bar,sid,p,day,seq)
            if sid in self.pending:
                if self.last_purchase[sid]>=day:
                    raise ValueError("同日买入后卖出")
                self.sell(sid,bar,day)
                self.orders[-1]["last_purchase"]=self.last_purchase[sid]
                if sid not in self.positions:
                    self.pending.remove(sid)
                    del self.last_purchase[sid]
        for order in planned:
            self.fill_order(order,bars.get(order.sid),day,seq)
        value=0.
        for sid,p in self.positions.items():
            b=bars.get(sid)
            if b is not None and b.mark_ok and positive(b.close):
                p.last_mark,p.last_session=b.close,seq
            value+=p.shares*p.last_mark
        self.equity=self.cash+(0. if terminal else value)
        if self.cash<-.000001 or len(self.positions)>4 or set(self.last_purchase)!=set(self.positions):
            raise ValueError("分笔补仓的资金或持仓不一致")
        self.nav.append(dict(date=day,equity=self.equity,cash=self.cash,marked_equity=self.cash+value,
                             positions=len(self.positions),terminal_inventory=value if terminal else 0.))


def summarize(book,nav,orders):
    f=orders.loc[orders.status.isin(["partial","filled"])]
    buy=f.loc[f.side.eq("buy")]
    sells=f.loc[f.side.eq("sell")]
    entry=buy.loc[buy.adding.eq(False)]
    first_sell=sells.drop_duplicates(["entry_day","security_id"])
    calendar=dict(zip(nav.date,range(len(nav))))
    days=first_sell.date.map(calendar)-first_sell.entry_day.map(calendar)
    equity=np.r_[INITIAL,nav.equity]
    ret=nav.equity.pct_change()
    ret.iloc[0]=nav.equity.iloc[0]/INITIAL-1
    if not sells.empty and not (sells.last_purchase<sells.date).all():
        raise ValueError("违反 T+1")
    if not f.empty and f.participation.max()>book.participation+1e-8:
        raise ValueError("超过成交容量")
    return dict(net=float(equity[-1]/INITIAL-1),marked_net=float(nav.marked_equity.iloc[-1]/INITIAL-1),
                cash_weight=float((nav.cash/nav.marked_equity).mean()),drawdown=float((equity/np.maximum.accumulate(equity)-1).min()),
                buys=len(buy),entries=len(entry),adds=len(buy)-len(entry),entry_median_rank=float(entry.raw_rank.median()) if len(entry) else None,
                median_holding=float(days.median()) if len(days) else None,costs=float((f.fee+f.slippage).sum()),
                corp_actions=book.corporate_actions,omitted_entitlement_reference=book.entitlement_reference,
                positions_at_end=int(nav.positions.iloc[-1]),last_inventory=float(nav.terminal_inventory.iloc[-1]),
                periods={name:float((1+ret[mask]).prod()-1) for name,mask in (
                    ("2021_2023",nav.date.lt("2024-01-01")),("since_2024",nav.date.ge("2024-01-01")),
                    ("since_2025_09",nav.date.ge("2025-09-01")))})


def run(write):
    file=CACHE/(INPUT_SHA+".json")
    if not file.exists() and write:
        prepare()
    manifest=json.loads(file.read_text(encoding="utf-8"))
    if fingerprint(manifest)!=INPUT_SHA:
        raise ValueError("输入指纹错误")
    reader=PublicationReader(load_settings())
    release=reader.json({"path":f"reports/{KIND}/releases/{RELEASE_SHA}.json","sha256":RELEASE_SHA})
    bundle=reader.json(release["inputs"])
    calendar,evidence=listing_evidence(reader,reader.json(bundle["market"]),bundle["months"][-1])
    dates=[d for d in manifest["calendar"] if d>=START]
    sample=stream(manifest,evidence,sorted(set(calendar)|set(manifest["calendar"])),first_day=START,warmup_month="2021-01",require_minute=False)
    books=[StagedAccount(p) for p in POLICIES]
    for seq,(day,prior,today) in enumerate(sample):
        if dates[seq]!=day:
            raise ValueError("日历有缺口")
        needed=set(prior.head(50).index)
        for book in books:
            needed.update(book.positions)
        cols=[k for k in BAR_COLS if k not in ("vwap0937","px0935","shares0937","high0937")]
        fields=today.loc[today.index.isin(needed),cols].copy()
        for col in cols[:-2]:
            fields[col]=fields[col].astype("float64")
        fields["is_st"]=~fields.is_st.eq(False).fillna(False)
        bars={r.Index:r for r in fields.itertuples()}
        for book in books:
            book.day(day,seq,prior,bars,seq>=len(dates)-10,seq==len(dates)-1)
    if seq+1!=len(dates):
        raise ValueError("缺失最后交易日")
    nav=[]
    orders=[]
    stats={}
    for book in books:
        n=pd.DataFrame(book.nav).assign(variant=book.policy.name)
        o=pd.DataFrame(book.orders).assign(variant=book.policy.name)
        stats[book.policy.name]=summarize(book,n,o)
        nav.append(n)
        orders.append(o)
    files=[Path(__file__),HERE/"bounded_protocol.md",HERE/"auction_roll.py",HERE/"morning_roll.py",
           HERE.parent/"short_term_strategies"/"account.py",HERE.parent/"short_term_strategies"/"inputs.py"]
    source=dict(inputs=INPUT_SHA,published=RELEASE_SHA,code={f.name:sha256(f) for f in files},core=release["implementation"])
    result=dict(version=fingerprint(source),start=dates[0],end=dates[-1],days=len(dates),stats=stats)
    print(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False),flush=True)
    if write:
        root=PROJECT_ROOT/"outputs"/"low_amount_roll_down"
        root.mkdir(parents=True,exist_ok=True)
        dest=root/("bounded-"+result["version"][:16])
        if not dest.exists():
            with TemporaryDirectory(dir=root) as tmp:
                stage=Path(tmp)/"publish"
                stage.mkdir()
                (stage/"summary.json").write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False),encoding="utf-8")
                (stage/"source.json").write_text(json.dumps(source,ensure_ascii=False,indent=2),encoding="utf-8")
                pd.concat(nav,ignore_index=True).to_csv(stage/"nav.csv.gz",index=False,compression="gzip")
                pd.concat(orders,ignore_index=True).to_csv(stage/"orders.csv.gz",index=False,compression="gzip")
                stage.rename(dest)
        elif json.loads((dest/"summary.json").read_text(encoding="utf-8"))!=result:
            raise ValueError("同一研究版本两次结果不同")
        print(dest)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write",action="store_true")
    run(parser.parse_args().write)
