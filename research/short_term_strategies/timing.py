"""Two pre-defined, lower-turnover event schedules with a separate pre-2020 quote check."""
from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
import numpy as np
import pandas as pd

from inputs import CACHE, FLAGS, KEY, LIMITS, PROJECT_ROOT, fingerprint, normalize_dates, read_auctions
from account import Account, INITIAL, positive
from signals import Intent
from quant_core import data_api, opening_auction
from quant_core.config import load_settings
from quant_core.lake import sha256
from quant_core.published_experiments import PublicationReader
from quant_core.research_stats import newey_west_tstat
from quant_core.universe_rules import UniverseFilterConfig, eligible_universe


PHASES = {"early_quote": ("2013-01-01", "2019-12-31"), "capacity_1": ("2020-03-02", "2023-12-31"),
          "capacity_2": ("2024-01-01", "2026-12-02")}
DELAYS = (0,5,10,15)
NAMES = ("month_turn", "washout_breadth")
FIELDS = [*KEY, "security_id", *FLAGS, "open", "close", "open_post", "post_chain", "amount_cny"]
CFG = UniverseFilterConfig(min_listed_sessions=60, min_avg_amount_20d_cny=50_000_000)


@dataclass(frozen=True)
class EpisodeRule:
    clock: str = "auction"
    cap: float = 1.03
    horizon: int = 4


class EventBook(Account):
    def __init__(self, stress):
        super().__init__(EpisodeRule(), stress=stress)
        self.active = None
        self.events = []

    def finish_event(self, equity):
        origin, day, seed, bought = self.active
        self.events.append(dict(origin=origin, entry=day, ret=equity/seed-1, bought=bought))
        self.active = None

    def advance(self, day, seq, bars, origin, intents, terminal):
        pre_cash = self.cash
        previously_held = bool(self.positions)
        for sid,pos in list(self.positions.items()):
            bar = bars.get(sid)
            self.corporate_action(bar, sid, pos, day, seq)
            if seq >= pos.due:
                self.sell(sid, bar, day)
        if self.active is not None and not self.positions:
            self.finish_event(self.cash)
        if origin is not None:
            if previously_held:
                self.events.append(dict(origin=origin, entry=day, ret=0., bought=0))
            else:
                for intent in intents:
                    self.buy(intent, bars.get(intent.sid), pre_cash/10, day, seq)
                self.active = (origin, day, pre_cash, len(self.positions))
                if not self.positions:
                    self.finish_event(self.cash)
        value = 0.
        for sid,pos in self.positions.items():
            b = bars.get(sid)
            if b is not None and b.mark_ok and positive(b.close):
                pos.last_mark, pos.last_session = b.close, seq
            value += pos.shares*pos.last_mark
        self.equity = self.cash if terminal else self.cash+value
        if terminal and self.active is not None:
            self.finish_event(self.equity)
        self.nav.append(dict(date=day,equity=self.equity,cash=self.cash,positions=len(self.positions),
                             terminal_inventory=value if terminal else 0.))


def month_input(reader, m, item, manifest, auctions, source):
    if m in manifest["months"]:
        rec = manifest["months"][m]
        path = CACHE/rec["file"]
        if sha256(path) != rec["sha256"]:
            raise ValueError("月度缓存指纹错误")
        return data_api.read_pinned_parquet(path, columns=[*FIELDS,*LIMITS,"auction_price",
                                            "auction_volume_shares","auction_amount_cny"])
    frame = normalize_dates(data_api.read_pinned_parquet(reader.file(item["inputs"]),columns=FIELDS))
    frame = frame.loc[~frame.stock_code.str.startswith(("30","688")) & frame.security_id.notna()].copy()
    core = item["source"]["base_core"]
    refs = [p for p in reader.json(core["manifest"])["files"] if p["table"]=="daily_prices"]
    parts = [data_api.read_pinned_parquet(reader.file({"path": (Path(core["root"])/p["path"]).as_posix(),
             "sha256":p["sha256"]}),columns=[*KEY,*LIMITS]) for p in refs]
    frame = frame.merge(normalize_dates(pd.concat(parts)),on=KEY,how="left",validate="one_to_one")
    if m >= "2020-01":
        day_refs = {d:auctions[d]["ref"] for d in item["calendar"]}
        source["auction_2020"].update(day_refs)
        frame = frame.merge(read_auctions(reader,day_refs),on=[*KEY,"security_id"],how="left",validate="one_to_one")
    else:
        for col in ("auction_price","auction_volume_shares","auction_amount_cny"):
            frame[col] = np.nan
    return frame


def rolling(raw, tail, first_quote):
    raw["mark_ok"] = (raw.identity_warning.eq(False) & raw.is_suspended.eq(False)
                      & raw.trade_status_native.astype(str).eq("0") & raw.units_verified.eq(True)).fillna(False)
    for sid, seq in raw.loc[raw.mark_ok & raw.close.gt(0)].groupby("security_id",sort=False).seq.min().items():
        first_quote.setdefault(sid,int(seq))
    window = raw if tail is None else pd.concat([tail,raw],ignore_index=True)
    with duckdb.connect(config={"threads":2}) as db:
        db.register("bars",window)
        f = db.execute("""
            SELECT *, avg(CASE WHEN mark_ok AND amount_cny>0 THEN amount_cny END) OVER w AS avg_amount_20d_cny,
                count(CASE WHEN mark_ok AND amount_cny>0 THEN 1 END) OVER w AS n,
                avg(CASE WHEN mark_ok THEN auction_amount_cny END) OVER w AS avg_auction,
                count(CASE WHEN mark_ok THEN auction_amount_cny END) OVER w AS auction_n,
                seq-lag(seq,19) OVER (PARTITION BY security_id ORDER BY seq) AS span
            FROM bars WINDOW w AS (PARTITION BY security_id ORDER BY seq ROWS BETWEEN 19 PRECEDING AND CURRENT ROW)
        """).df()
    f = f.loc[f.seq.ge(raw.seq.min())].copy()
    f["listed_sessions"] = f.seq-f.security_id.map(first_quote)+1
    f["eligible"] = eligible_universe(f,CFG) & f.n.eq(20) & f.span.eq(19) & f.pre_close.gt(0)
    return f,window.loc[window.seq.ge(raw.seq.max()-18)].copy()


def paired(events):
    f = pd.DataFrame(events)
    wide = f.pivot(index="origin",columns="delay",values="ret").reindex(columns=DELAYS)
    complete = wide.dropna()
    diff = complete[0]-complete[[5,10,15]].mean(axis=1)
    nw = newey_west_tstat(diff,lag=2)
    return dict(events=len(wide), paired=len(complete), main_mean=float(complete[0].mean()),
                timing_premium=float(diff.mean()), nw_t=nw.t_stat, p=nw.p_value_two_sided)


def run(manifest, ref):
    reader = PublicationReader(load_settings())
    market = reader.json(manifest["market"])
    registry = opening_auction.releases(reader.settings)
    source = dict(market=manifest["market"], recent_manifest=ref, auction_2020={})
    cal = sorted({d for v in market["months"].values() for d in v["calendar"] if d>="2012-08-01"}
                 | set(manifest["calendar"]))
    idx = {d:i for i,d in enumerate(cal)}
    bounds = {k:(min(idx[d] for d in cal if lo<=d<=hi),max(idx[d] for d in cal if lo<=d<=hi))
              for k,(lo,hi) in PHASES.items()}
    schedules = defaultdict(dict)
    last_panic, first_quote = {}, {}
    early, pending, books = [], defaultdict(list), {}
    tail = prev = prev_breadth = prior_breadth = None
    for m in sorted({d[:7] for d in cal}):
        raw = month_input(reader,m,market["months"].get(m),manifest,registry,source)
        raw["seq"] = raw.trade_date.map(idx)
        frame,tail = rolling(raw,tail,first_quote)
        for day,g in frame.groupby("trade_date",sort=True):
            seq = idx[day]
            phase = next((p for p,(lo,hi) in bounds.items() if lo<=seq<=hi),None)
            today = g.set_index("security_id")
            pool = today.loc[today.eligible]
            breadth = pool.close.gt(pool.pre_close).mean() if len(pool) else np.nan
            if phase and prev is not None:
                if seq<=bounds[phase][1]-24:
                    triggers = {"month_turn": cal[seq+1][:7]!=day[:7], "washout_breadth":
                                (prior_breadth>.15 and prev_breadth<=.15 and seq-last_panic.get(phase,-100)>=10)}
                    for name,triggered in triggers.items():
                        if triggered:
                            if name=="washout_breadth":
                                last_panic[phase]=seq
                            for offset in DELAYS:
                                schedules[seq+offset][name,offset]=day
                due = schedules.get(seq,{})
                needed = set(prev.index) if due else set()
                if phase=="early_quote":
                    for origin,name,offset,entry,positions in pending.pop(seq,[]):
                        ratios = []
                        for sid,entry_px,chain in positions:
                            if sid in today.index and today.at[sid,"mark_ok"] and today.at[sid,"post_chain"]==chain:
                                price = today.at[sid,"open_post"]
                                if positive(price):
                                    ratios.append(price/entry_px-1)
                        early.append(dict(origin=origin,rule=name,delay=offset,entry=entry,
                                          ret=float(np.mean(ratios)) if len(ratios)==10 else None,
                                          valid_names=len(ratios)))
                    if due:
                        positions = [(sid,today.at[sid,"open_post"],today.at[sid,"post_chain"]) for sid in prev.index
                                     if sid in today.index and today.at[sid,"mark_ok"] and positive(today.at[sid,"open_post"])]
                        for (name,offset),origin in due.items():
                            pending[seq+4].append((origin,name,offset,day,positions))
                else:
                    matches = []
                    for name in NAMES:
                        for offset in DELAYS:
                            for stress in (False,True):
                                key = phase,name,offset,stress
                                if key not in books:
                                    books[key] = EventBook(stress)
                                book = books[key]
                                needed.update(book.positions)
                                matches.append((book,due.get((name,offset))))
                    relevant = today.loc[today.index.isin(needed),["close","mark_ok","is_st","pre_close","limit_up",
                                         "limit_down","auction_price","auction_volume_shares"]].copy()
                    relevant["is_st"] = ~relevant.is_st.eq(False).fillna(False)
                    bars = {r.Index:r for r in relevant.itertuples()}
                    intents = [Intent(r.Index,r.close,r.avg_amount_20d_cny,r.avg_auction)
                               for r in prev.itertuples() if r.auction_n==20 and positive(r.avg_auction)] if due else []
                    for book,origin in matches:
                        book.advance(day,seq,bars,origin,intents,seq==bounds[phase][1])
            ranked = pool.sort_values(["avg_amount_20d_cny","stock_code"],ascending=[False,True]).head(10)
            prev = ranked[["close","avg_amount_20d_cny","avg_auction","auction_n"]]
            prior_breadth,prev_breadth = prev_breadth,breadth
        if m.endswith("-12"):
            print("择时复核至",m,flush=True)
    event_frames, curves = [pd.DataFrame(early).assign(phase="early_quote",scenario="quote")], []
    result = {"early_quote":{}, "capacity_1":{}, "capacity_2":{}}
    for name in NAMES:
        result["early_quote"][name] = paired([e for e in early if e["rule"]==name])
    for phase in ("capacity_1","capacity_2"):
        for name in NAMES:
            result[phase][name]={}
            for stress in (False,True):
                events, navs = [], []
                mode = "stress" if stress else "base"
                for offset in DELAYS:
                    book = books[phase,name,offset,stress]
                    events.extend(dict(e,delay=offset) for e in book.events)
                    n = pd.DataFrame(book.nav)
                    navs.append(n)
                    curves.append(n.assign(phase=phase,rule=name,scenario=mode,delay=offset))
                event_frames.append(pd.DataFrame(events).assign(phase=phase,rule=name,scenario=mode))
                stats = paired(events)
                v = np.r_[INITIAL,navs[0].equity]
                stats.update(net=float(v[-1]/INITIAL-1),
                             peer_net=float(np.mean([n.equity.iloc[-1]/INITIAL-1 for n in navs[1:]])),
                             max_drawdown=float((v/np.maximum.accumulate(v)-1).min()),
                             bought_events=sum(e["bought"]>0 for e in events if e["delay"]==0),
                             terminal_inventory=float(navs[0].terminal_inventory.iloc[-1]),
                             corp_actions=books[phase,name,0,stress].corporate_actions)
                result[phase][name][mode]=stats
    passed=[]
    for name in NAMES:
        early_stats=result["early_quote"][name]
        early_ok=(early_stats["paired"]>=.9*early_stats["events"] and early_stats["main_mean"]>0
                  and early_stats["timing_premium"]>0)
        base=[result[p][name]["base"] for p in ("capacity_1","capacity_2")]
        stress=result["capacity_2"][name]["stress"]
        adjusted=min(1.,10*base[1]["p"])
        base[1]["adjusted_p"]=adjusted
        base[1]["passed"]=(early_ok and all(s["bought_events"]>=20 and s["net"]>0 and s["net"]>s["peer_net"]
                           for s in base) and stress["net"]>0 and stress["net"]>stress["peer_net"] and adjusted<=.10)
        if base[1]["passed"]:
            passed.append(name)
    return result,passed,pd.concat(event_frames,ignore_index=True),pd.concat(curves,ignore_index=True),source


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs",type=Path,required=True)
    parser.add_argument("--write",action="store_true")
    args=parser.parse_args()
    manifest=json.loads(args.inputs.read_text(encoding="utf-8"))
    if fingerprint(manifest)!=args.inputs.stem:
        raise ValueError("输入指纹不符")
    result,passed,events,nav,source=run(manifest,args.inputs.name)
    print(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False),flush=True)
    if args.write:
        folder=Path(__file__).resolve().parent
        source["code"]={n:sha256(folder/n) for n in ("timing.py","inputs.py","account.py","signals.py","timing.md")}
        version=fingerprint(source)
        root=PROJECT_ROOT/"outputs"/"short_term_timing"
        root.mkdir(parents=True,exist_ok=True)
        dest=root/version[:16]
        summary=json.dumps(dict(version=version,passed=passed,results=result),ensure_ascii=False,indent=2,allow_nan=False)
        if not dest.exists():
            with TemporaryDirectory(dir=root) as d:
                stage=Path(d)/"study"
                stage.mkdir()
                (stage/"summary.json").write_text(summary,encoding="utf-8")
                (stage/"inputs.json").write_text(json.dumps(source,indent=2),encoding="utf-8")
                events.to_csv(stage/"events.csv",index=False,encoding="utf-8-sig")
                nav.to_csv(stage/"accounts.csv.gz",index=False,compression="gzip")
                stage.rename(dest)
        elif (dest/"summary.json").read_text(encoding="utf-8")!=summary:
            raise ValueError("同一版本的择时结果不一致")
        print(dest)
