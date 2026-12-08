"""Check whether the fixed ten-session liquidation actually clears in continuous trading.

For every compared main-board account, first sell at the original opening auction.
After confirmations, offer the remaining shares at 99% of the 09:35, 09:45 and 09:55
observations, using only the complete 09:37, 09:47 and 09:57 bars for simulated fills.
Each child expires after its bar. Require that the entire bar clears the limit and cap
the child at the account's existing participation rate. No purchases in this window.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from auction_roll import data_api
from morning_roll import Account, CACHE, HERE, INITIAL, INPUT_SHA, OPEN_RULE, PROJECT_ROOT
from morning_roll import PublicationReader, fingerprint, load_settings, positive, sha256
from account import Position


ROOT=PROJECT_ROOT/"outputs"/"low_amount_roll_down"
FAMILIES=("bounded-0c280f1a159b6dc6","morning-43b8657bf3d845f0")
WINDOWS=((575,577),(585,587),(595,597))


def starting_positions(orders,asof):
    positions={}
    for r in orders.loc[orders.date.le(asof)].itertuples():
        sid=r.security_id
        if r.side=="action":
            positions[sid].shares=int(r.shares)
        elif r.status in ("filled","partial"):
            if r.side=="buy":
                if sid not in positions:
                    positions[sid]=Position(0,0,r.date,r.price,-1)
                positions[sid].shares+=int(r.shares)
            else:
                positions[sid].shares-=int(r.shares)
                if positions[sid].shares==0:
                    del positions[sid]
    return positions


def load_market(m,held,start,last):
    reader=PublicationReader(load_settings())
    days=m["calendar"]
    frames=[]
    clock={}
    refs={}
    for month,part in sorted(m["months"].items()):
        if month<start[:7]:
            continue
        path=CACHE/part["file"]
        if sha256(path)!=part["sha256"]:
            raise ValueError("日行情哈希错误")
        cols=["trade_date","security_id","close","pre_close","limit_down","auction_price","auction_volume_shares",
              "identity_warning","units_verified","is_suspended","trade_status_native"]
        item=data_api.read_pinned_parquet(path,columns=cols)
        item=item.loc[item.security_id.isin(held)].copy()
        item["mark_ok"]=(item.identity_warning.eq(False)&item.units_verified.eq(True)&item.is_suspended.eq(False)
                         &item.trade_status_native.astype(str).eq("0")).fillna(False)
        for col in ["close","pre_close","limit_down","auction_price","auction_volume_shares"]:
            item[col]=item[col].astype("float64")
        frames.append(item)
        if month<last[0][:7]:
            continue
        receipt=json.loads((CACHE/part["receipt"]).read_text(encoding="utf-8"))
        if receipt["sha256"]!=part["sha256"] or fingerprint([m["code"],receipt["sources"]]) not in part["file"]:
            raise ValueError("未能核对分钟分区来源")
        for day,ref in receipt["sources"]["minutes"].items():
            if day not in last:
                continue
            doc=reader.json(ref)
            data=reader.file(doc["files"]["plain"])
            bars=data_api.read_pinned_parquet(data,columns=["security_id","bar_time","close","low","high","volume_shares","amount_cny"])
            bars=bars.loc[bars.security_id.isin(held)].copy()
            stamps=bars.bar_time.to_numpy(dtype="datetime64[m]")
            if not (stamps.astype("datetime64[D]")==np.datetime64(day)).all():
                raise ValueError("分钟分区日期不匹配")
            bars["minute"]=stamps.astype(np.int64)%1440
            bars=bars.loc[bars.minute.isin([t for pair in WINDOWS for t in pair])]
            if bars.duplicated(["security_id","minute"]).any():
                raise ValueError("重复分钟报价")
            bars["vwap"]=bars.amount_cny/bars.volume_shares.where(bars.volume_shares.gt(0))
            valid=bars.vwap.between(bars.low-.005,bars.high+.005)&bars.close.between(bars.low,bars.high)&bars.low.gt(0)
            clean=bars.loc[valid]
            clock[day]={(r.security_id,r.minute):r for r in clean.itertuples()}
            refs[day]=ref
    if set(clock)!=set(last):
        raise ValueError("退出期缺少分钟分区")
    frame=pd.concat(frames,ignore_index=True).sort_values("trade_date")
    frame["seq"]=frame.trade_date.map({d:i for i,d in enumerate(days)})
    return frame,clock,refs


def sell_minutes(book,day,bars,clock):
    for quote,end in WINDOWS:
        for sid,p in list(book.positions.items()):
            signal=clock.get((sid,quote))
            tape=clock.get((sid,end))
            if signal is None or tape is None or sid not in bars or not positive(bars[sid].limit_down):
                continue
            limit=max(math.ceil(signal.close*.99*100-1e-8)/100,bars[sid].limit_down)
            capacity=math.floor(tape.volume_shares*book.participation)
            shares=p.shares if capacity>=p.shares else capacity//100*100
            if shares<=0 or tape.low<=limit+.005:
                continue
            gross=shares*tape.vwap
            fee,slip=book.costs(gross,True,day,shares/tape.volume_shares)
            if (gross-slip)/shares<limit:
                continue
            book.cash+=gross-fee-slip
            p.shares-=shares
            book.trace(day,"sell",sid,"minute_fill",end_minute=end,shares=shares,price=tape.vwap,
                       fee=fee,slippage=slip,market_shares=tape.volume_shares,participation=shares/tape.volume_shares,
                       sell_limit=limit,observed_low=tape.low,entry_day=p.entry_day)
            if p.shares==0:
                del book.positions[sid]


def replay(nav,positions,market,clock,last,with_minutes,name):
    asof=nav.loc[nav.date.lt(last[0])].iloc[-1]
    book=Account(OPEN_RULE,stress=name.endswith("_stress"),audit=True)
    book.cash=float(asof.cash)
    book.positions=deepcopy(positions)
    for sid,p in book.positions.items():
        quotes=market.loc[market.security_id.eq(sid)&market.trade_date.between(p.entry_day,asof.date)&market.mark_ok&market.close.gt(0)]
        if not quotes.empty:
            q=quotes.iloc[-1]
            p.last_mark,p.last_session=float(q.close),int(q.seq)
    marks=sum(p.shares*p.last_mark for p in book.positions.values())
    if abs(book.cash+marks-asof.marked_equity)>.001:
        raise ValueError("期初现金与持仓估值未能复原")
    series=[]
    for day in last:
        today=market.loc[market.trade_date.eq(day)]
        bars={r.security_id:r for r in today.itertuples()}
        for sid,p in list(book.positions.items()):
            bar=bars.get(sid)
            if bar is not None:
                book.corporate_action(bar,sid,p,day,int(bar.seq))
            book.sell(sid,bar,day)
        if with_minutes:
            sell_minutes(book,day,bars,clock[day])
        for sid,p in book.positions.items():
            bar=bars.get(sid)
            if bar is not None and bar.mark_ok and positive(bar.close):
                p.last_mark,p.last_session=bar.close,int(bar.seq)
        value=sum(p.last_mark*p.shares for p in book.positions.values())
        series.append(dict(date=day,cash=book.cash,marked_equity=book.cash+value,positions=len(book.positions)))
    final=series[-1]
    if not with_minutes:
        actual=nav.set_index("date").loc[last,["cash","marked_equity","positions"]]
        computed=pd.DataFrame(series).set_index("date")[actual.columns]
        if not np.allclose(actual,computed,rtol=0,atol=1e-5):
            raise ValueError(f"未能复原 {name} 原账户十天逐日变动")
    curve=pd.concat([nav.loc[nav.date.lt(last[0]),["date","cash","marked_equity","positions"]],pd.DataFrame(series)])
    cash_net=float(final["cash"]/INITIAL-1)
    affected=[o for o in book.orders if o["status"]=="minute_fill"]
    draw=np.r_[INITIAL,curve.marked_equity.to_numpy()]
    result=dict(net_cash=cash_net,marked_net=final["marked_equity"]/INITIAL-1,left=final["positions"],
                cash_weight=float((curve.cash/curve.marked_equity).mean()),marked_drawdown=float((draw/np.maximum.accumulate(draw)-1).min()),
                exits_at_minutes=len(affected),minute_gross=sum(o["price"]*o["shares"] for o in affected),
                first_flat=next((r["date"] for r in series if r["positions"]==0),None),
                periods={cut:float(final["cash"]/curve.loc[curve.date.lt(cut),"marked_equity"].iloc[-1]-1)
                         for cut in ("2024-01-01","2025-09-01") if curve.date.lt(cut).any()})
    return result,book.orders


def run(write):
    m=json.loads((CACHE/(INPUT_SHA+".json")).read_text(encoding="utf-8"))
    if fingerprint(m)!=INPUT_SHA:
        raise ValueError("冻结输入哈希不一致")
    last=m["calendar"][-10:]
    snapshots={}
    evidence={}
    for family in FAMILIES:
        path=ROOT/family
        nav=pd.read_csv(path/"nav.csv.gz")
        orders=pd.read_csv(path/"orders.csv.gz")
        evidence[family]={k:sha256(path/k) for k in ("summary.json","orders.csv.gz","nav.csv.gz")}
        for name,curve in nav.groupby("variant"):
            snapshot=starting_positions(orders.loc[orders.variant.eq(name)],m["calendar"][-11])
            snapshots[(family,name)]=(curve,snapshot)
    ids={s for _,p in snapshots.values() for s in p}
    start=min(p.entry_day for _,ps in snapshots.values() for p in ps.values())
    market,clock,refs=load_market(m,ids,start,last)
    result={}
    trades=[]
    for (_,name),(nav,positions) in snapshots.items():
        original,_=replay(nav,positions,market,clock,last,False,name)
        extra,orders=replay(nav,positions,market,clock,last,True,name)
        result[name]=dict(auction=original,continuous=extra)
        trades.extend(dict(variant=name,**o) for o in orders)
    source=dict(source_families=evidence,minute_refs=refs,manifest=INPUT_SHA,code=sha256(Path(__file__)))
    version=fingerprint(source)
    print(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False))
    if write:
        dest=ROOT/("exit-"+version[:16])
        payload=json.dumps(dict(version=version,dates=last,results=result),ensure_ascii=False,indent=2,allow_nan=False)
        if not dest.exists():
            with TemporaryDirectory(dir=ROOT) as tmp:
                stage=Path(tmp)/"publish"
                stage.mkdir()
                (stage/"summary.json").write_text(payload,encoding="utf-8")
                (stage/"source.json").write_text(json.dumps(source,ensure_ascii=False,indent=2),encoding="utf-8")
                pd.DataFrame(trades).to_csv(stage/"orders.csv.gz",index=False,compression="gzip")
                stage.rename(dest)
        elif (dest/"summary.json").read_text(encoding="utf-8")!=payload:
            raise ValueError("同一退出检验出现不同结果")
        print(dest)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write",action="store_true")
    run(parser.parse_args().write)
