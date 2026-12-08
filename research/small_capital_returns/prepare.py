"""Read the published stock universe, rank inputs and actual continuous-auction volumes."""
from __future__ import annotations

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
import numpy as np
import pandas as pd

from common import (CACHE, FLAGS, HERE, KEY, LAST, PRIOR, PRIOR_CACHE, RECENT, PublicationReader,
                    cushion, data_api, fingerprint, json_new, limits, load_settings, old_inputs,
                    prior_month, read_frame, read_json, sha256, write_frame)
from quant_core.capacity_inputs import listed_sessions, listing_evidence
from quant_core.opening_auction import releases as auction_releases
from quant_core.research_stats import validate_economic_formula
from quant_core.universe_rules import UniverseFilterConfig, eligible_universe

POOL = UniverseFilterConfig(min_listed_sessions=120, min_avg_amount_20d_cny=1_000_000)
QUOTE = ["open", "high", "low", "close", "pre_close", "limit_up", "limit_down", "volume_shares", "amount_cny"]
AUCTION = ["auction_price", "auction_volume_shares", "auction_amount_cny"]


def normalize(frame):
    frame["trade_date"] = pd.to_datetime(frame.trade_date).dt.strftime("%Y-%m-%d")
    return frame


def mainboard(frame):
    return frame.loc[frame.stock_code.str.startswith(("600","601","603","605","000","001","002","003"))].copy()


def save_part(root, month, frame, meta):
    dest = root / month
    if not dest.exists():
        with TemporaryDirectory(dir=root) as tmp:
            stage = Path(tmp)/"part"
            stage.mkdir()
            info = write_frame(stage, "data.parquet", frame)
            json_new(stage/"receipt.json", {**info,"meta":meta})
            stage.rename(dest)
    info = read_json(dest/"receipt.json")
    if sha256(dest/"data.parquet") != info["sha256"] or info["rows"]!=len(frame) or info["meta"]!=meta:
        raise ValueError("研究月分区与回执不符 " + month)
    return {**info,"file":month+"/data.parquet"}


def auctions(reader, refs):
    parts=[]
    for day,ref in sorted(refs.items()):
        doc=reader.json(ref)
        a=normalize(data_api.read_pinned_parquet(reader.file(doc["data"]),columns=[*KEY,"stock_code","status",*AUCTION]))
        if doc["trade_date"]!=day or len(a)!=doc["expected"] or not a.trade_date.eq(day).all():
            raise ValueError("竞价日期或行数错误 " + day)
        a.loc[~a.status.isin(["traded","no_trade"]),AUCTION]=np.nan
        a.loc[a.status.eq("no_trade"),["auction_volume_shares","auction_amount_cny"]]=0.
        a.loc[~a.status.eq("traded"),"auction_price"]=np.nan
        parts.append(mainboard(a).drop(columns="status"))
    return pd.concat(parts,ignore_index=True) if parts else None


def historical_month(reader, item, finance):
    fields=[*KEY,"stock_code",*FLAGS,"open","high","low","close","volume_shares","amount_cny"]
    f=mainboard(normalize(data_api.read_pinned_parquet(reader.file(item["data"]),columns=fields)))
    b=item["source"]["base_core"]
    native=[]
    for ref in reader.json(b["manifest"])["files"]:
        if ref["table"]=="daily_prices":
            path=reader.file({"path":(Path(b["root"])/ref["path"]).as_posix(),"sha256":ref["sha256"]})
            native.append(normalize(data_api.read_pinned_parquet(path,columns=["stock_code","trade_date","pre_close","limit_up","limit_down"])))
    f=f.merge(pd.concat(native,ignore_index=True),on=["stock_code","trade_date"],how="left",validate="one_to_one")
    if finance:
        fin=normalize(data_api.read_pinned_parquet(reader.file(finance),columns=[*KEY,"vendor_log_market_cap",
                                      "parent_earnings_yield_ttm","ordinary_book_to_vendor_market_cap"]))
        f=f.merge(fin.rename(columns={"vendor_log_market_cap":"size","parent_earnings_yield_ttm":"ep",
                                      "ordinary_book_to_vendor_market_cap":"bp"}),on=KEY,how="left",validate="one_to_one")
    else:
        f[["size","ep","bp"]]=np.nan
    return f


def late_month(reader, days, close, auc):
    cols=["stock_code","trade_date",*FLAGS,*QUOTE,"market_cap_cny","ep","bp","finance_checked","disclosure_date"]
    f=mainboard(normalize(pd.concat([data_api.read_pinned_parquet(reader.file(close["days"][d]["data"]),columns=cols)
                                     for d in days],ignore_index=True)))
    f["size"]=np.log(f.market_cap_cny.where(f.market_cap_cny.gt(0)))
    fin_ok=f.finance_checked.eq(True) & pd.to_datetime(f.disclosure_date).lt(pd.to_datetime(f.trade_date))
    f.loc[~fin_ok,["ep","bp"]]=np.nan
    return f.merge(auc[["stock_code",*KEY]],on=["stock_code","trade_date"],how="left",validate="one_to_one").dropna(subset="security_id")


def rolling(w, start):
    with duckdb.connect(config={"threads":"3","memory_limit":"1GB"}) as con:
        return con.execute("""
        SELECT security_id, session,
          CASE WHEN count(amt) OVER w20=20 THEN avg(amt) OVER w20 END AS avg_amount_20d_cny,
          CASE WHEN count(lr) OVER w20=20 THEN sum(lr) OVER w20 END AS r20,
          CASE WHEN count(lr) OVER w60=60 THEN stddev_samp(lr) OVER w60 END AS vol60,
          CASE WHEN count(lr) OVER w120=120 THEN sum(lr) OVER w120 END AS r120
        FROM w WINDOW named AS (PARTITION BY security_id ORDER BY session),
          w20 AS (named RANGE BETWEEN 19 PRECEDING AND CURRENT ROW),
          w60 AS (named RANGE BETWEEN 59 PRECEDING AND CURRENT ROW),
          w120 AS (named RANGE BETWEEN 119 PRECEDING AND CURRENT ROW)
        QUALIFY session>=?
        """,[int(start)]).df()


def minute_caps(reader, day, ref, native):
    doc=reader.json(ref)
    bars=data_api.read_pinned_parquet(reader.file(doc["files"]["plain"]),
                   columns=["security_id","bar_time","high","low","volume_shares","amount_cny"])
    stamps=bars.bar_time.to_numpy(dtype="datetime64[m]")
    if pd.isna(stamps).any() or not (stamps.astype("datetime64[D]")==np.datetime64(day)).all():
        raise ValueError("分钟分区日期不一致 " + day)
    clock=stamps.astype("int64")%1440
    codes,ids=pd.factorize(bars.security_id,sort=False)
    if (codes<0).any():
        raise ValueError("分钟证券身份缺失")
    base=native.set_index("security_id").reindex(ids)
    b,s=limits(base.pre_close.to_numpy(dtype=float),base.limit_up.to_numpy(dtype=float),base.limit_down.to_numpy(dtype=float))
    h=bars.high.to_numpy(dtype=float); l=bars.low.to_numpy(dtype=float)
    v=bars.volume_shares.to_numpy(dtype=float); amt=bars.amount_cny.to_numpy(dtype=float)
    vw=np.divide(amt,v,out=np.zeros_like(amt),where=v>0)
    good=((clock>=572)&(clock<=690) | (clock>=781)&(clock<=896)) & (v>0) & (l>0) & (h>=l) & (vw>=l-.005) & (vw<=h+.005)
    out=pd.DataFrame({"security_id":ids,"trade_date":day})
    for stress,rate,tag in ((False,.01,"base"),(True,.005,"stress")):
        lot=np.floor(v*rate/100)*100
        for side,gate in (("buy",h<(b/(1+cushion(stress)))[codes]-.005),
                          ("sell",l>(s/(1-cushion(stress)))[codes]+.005)):
            valid=good & gate
            out[f"{side}_{tag}"]=np.bincount(codes[valid],weights=lot[valid],minlength=len(ids)).astype("int64")
    return out.loc[base.stock_code.notna().to_numpy()]


def prepare_minutes(prior, reader, root, months):
    out={}
    for month in months:
        refs=prior_month(prior,month)["minutes"]
        receipt=root/month/"receipt.json"
        if receipt.exists():
            info=read_json(receipt)
            if sha256(root/month/"data.parquet")!=info["sha256"] or info["meta"]!={"minutes":refs}:
                raise ValueError("分钟缓存与来源不一致")
            out[month]={**info,"file":month+"/data.parquet"}
            continue
        native=read_frame(PRIOR_CACHE,prior["months"][month],columns=[*KEY,"stock_code","pre_close","limit_up","limit_down"])
        groups=dict(tuple(native.groupby("trade_date",sort=False)))
        frames=[minute_caps(reader,d,ref,groups[d]) for d,ref in sorted(refs.items()) if RECENT<=d<=LAST]
        out[month]=save_part(root,month,pd.concat(frames,ignore_index=True),{"minutes":refs})
        if month.endswith(("-03","-06","-09","-12")):
            print("分钟可成交量已核对至",month,flush=True)
    return out


def prepare_daily(prior, reader, settings, root, months, year2020):
    bundle=reader.json(prior["capacity"])
    market=reader.json(prior["market"]); close=reader.json(prior["closing"])
    calendar,first=listing_evidence(reader,market,"2026-10")
    cal=pd.Index(sorted(set(calendar)|set(prior["calendar"])))
    out={}; tail=pd.DataFrame()
    for month in months:
        days=[d for d in cal if d.startswith(month) and d<=LAST]
        if month in prior["months"]:
            refs=prior_month(prior,month)["auction"]
        else:
            refs={d:year2020[d] for d in days if d in year2020}
        auc=auctions(reader,refs)
        fin=bundle["finance"].get(month,{}).get("data")
        if month in market["months"]:
            f=historical_month(reader,market["months"][month],fin)
        else:
            f=late_month(reader,days,close,auc)
        if auc is None:
            f[AUCTION]=np.nan
        else:
            f=f.merge(auc,on=[*KEY,"stock_code"],how="left",validate="one_to_one")
        if f.duplicated(KEY).any() or set(f.trade_date)!=set(days):
            raise ValueError("不完整的当月证券日历 " + month)
        f["session"]=cal.get_indexer(f.trade_date)
        f["listed_sessions"]=listed_sessions(f,cal,first)
        f["mark_ok"]=(f.identity_warning.eq(False)&f.units_verified.eq(True)&f.is_suspended.eq(False)
                      &f.trade_status_native.astype(str).eq("0")).fillna(False)
        good=f.mark_ok & f.close.gt(0) & f.volume_shares.gt(0) & f.amount_cny.gt(0)
        f["amt"]=f.amount_cny.where(good)
        f["lr"]=np.log((f.close/f.pre_close.where(f.pre_close.gt(0))).where(good))
        cols=["security_id","session","amt","lr"]
        history=pd.concat([tail,f[cols]],ignore_index=True)
        ws=rolling(history,f.session.min())
        tail=history.loc[history.session.ge(f.session.max()-118),cols].copy()
        f=f.merge(ws,on=["security_id","session"],validate="one_to_one")
        f["eligible"]=eligible_universe(f,POOL) & f.r20.notna()
        f["is_st"]=~f.is_st.eq(False).fillna(False)
        bad=f.auction_price.gt(0)&f.open.sub(f.auction_price).abs().gt(.005)
        f.loc[bad,AUCTION]=np.nan
        keep=[*KEY,"session","stock_code","eligible","mark_ok","is_st",*QUOTE,*AUCTION,
              "avg_amount_20d_cny","r20","r120","vol60","ep","bp","size"]
        meta={"auction":refs,"finance":fin,"auction_price_conflicts":int(bad.sum()),"days":days}
        out[month]=save_part(root,month,f[keep].sort_values(KEY),meta)
        if month.endswith("-12"):
            print("日线及因果特征已核对至",month,flush=True)
    return out


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind",choices=("daily","minutes"))
    parser.add_argument("--write",action="store_true",required=True)
    args=parser.parse_args()
    validate_economic_formula("-rolling_mean(amount_cny, 20)")
    prior=old_inputs(); settings=load_settings(); reader=PublicationReader(settings)
    code={f:sha256(HERE/f) for f in ("prepare.py","common.py")}
    if args.kind=="daily":
        year2020={day:x["ref"] for day,x in auction_releases(settings).items() if day.startswith("2020-")}
        market=reader.json(prior["market"])
        months=sorted(set(market["months"]) | set(prior["months"]))
    else:
        year2020={};months=sorted(m for m in prior["months"] if RECENT[:7]<=m<=LAST[:7])
    source={"kind":args.kind,"prior":PRIOR,"market":prior["market"],"closing":prior["closing"],
            "capacity":prior["capacity"],"year2020_auction":year2020,"code":code}
    root=CACHE/(args.kind+"-"+fingerprint(source)[:16]);root.mkdir(parents=True,exist_ok=True)
    file=root/"manifest.json"
    if file.exists():
        old=read_json(file)
        if old["source"]!=source or fingerprint(old["months"])!=old["months_hash"]:
            raise ValueError("源清单已变化")
        for ref in old["months"].values():
            if sha256(root/ref["file"])!=ref["sha256"]:
                raise ValueError("源数据缓存已变化")
    else:
        parts=(prepare_daily(prior,reader,settings,root,months,year2020) if args.kind=="daily"
               else prepare_minutes(prior,reader,root,months))
        json_new(file,{"source":source,"months":parts,"months_hash":fingerprint(parts)})
    print(file,flush=True)


if __name__=="__main__":
    main()
