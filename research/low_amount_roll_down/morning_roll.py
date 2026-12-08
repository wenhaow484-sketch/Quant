"""Use confirmed opening results for a second round of orders after 09:35."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from auction_roll import HERE, KIND, PROJECT_ROOT, RELEASE_SHA, data_api, fingerprint, listing_evidence, load_settings
from auction_roll import PublicationReader, ranked_pool, sha256
from account import Account, INITIAL, positive
from inputs import CACHE, prepare
from signals import Intent, Rule


FIRST = "2024-10-08"
INPUT_SHA = "aa526247cf632cb2180434ad4e6b43eb4354d0d3ed61767d853df7d44ade000b"
OPEN_RULE = Rule("top_four", "auction", "开盘前四", 1.03)
LATE_RULE = Rule("reserve", "0937", "开盘后递补", 1.01)
BAR_COLS = ["close", "pre_close", "limit_up", "limit_down", "auction_price", "auction_volume_shares",
            "px0935", "vwap0937", "high0937", "shares0937", "mark_ok", "is_st"]
ASOF = ["auction_price", "auction_amount_cny", "px0935", "is_st", "limit_up"]


def secondary_list(prior, morning, mode):
    eligible = prior.join(morning[ASOF], how="inner", validate="one_to_one")
    limit = np.floor(eligible.px0935*1.01*100+1e-8)/100
    max_order = np.minimum(eligible.avg_amount_20d_cny*.001, eligible.auction_amount_cny*.01)
    minimum = np.maximum(25_000 if mode == "roll" else 0, limit*100)
    ok = (eligible.auction_price.gt(0) & eligible.px0935.gt(0) & eligible.px0935.lt(eligible.limit_up-.005)
          & eligible.is_st.eq(False) & max_order.ge(minimum))
    if mode == "retry_four":
        ok &= eligible.raw_rank.le(4)
    return eligible.loc[ok].assign(max_order=max_order.loc[ok]).sort_values("raw_rank")


class ReserveAccount(Account):
    def __init__(self, mode):
        super().__init__(OPEN_RULE, audit=True)
        self.mode = mode
        self.origins = {}
        self.pending_sales = set()

    def buy_round(self, frame, bars, available, cash, exclude, day, seq, *, later):
        if available <= 0 or cash <= 0:
            return
        candidates = frame.loc[~frame.index.isin(exclude)].head(available)
        budget = min(cash/available, self.equity/4)
        self.rule = LATE_RULE if later else OPEN_RULE
        for row in candidates.itertuples():
            sid = row.Index
            reference = row.px0935 if later else row.close
            intent = Intent(sid, reference, row.avg_amount_20d_cny, row.avg_auction_20d_cny)
            allowance = min(budget, row.max_order) if later else budget
            gross, _ = self.buy(intent, bars.get(sid), allowance, day, seq)
            self.orders[-1].update(round="09:37" if later else "09:25", raw_rank=int(row.raw_rank),
                                   available_cash_before=cash)
            if gross:
                self.origins[sid] = "late" if later else "auction"

    def day(self, date, seq, bars, raw, reserve, drain, terminal):
        before, starting_cash = set(self.positions), self.cash
        raw_top = raw.head(4)
        active = set(raw_top.index)
        self.pending_sales |= {sid for sid in before if drain or (self.origins[sid]=="auction" and sid not in active)}
        attempts = self.pending_sales.copy()
        for sid in sorted(before):
            self.corporate_action(bars.get(sid), sid, self.positions[sid], date, seq)
            if sid in attempts:
                self.sell(sid, bars.get(sid), date)
                self.orders[-1].update(round="09:25", origin=self.origins[sid])
                if sid not in self.positions:
                    self.origins.pop(sid)
                    self.pending_sales.discard(sid)
        if not drain:
            self.buy_round(raw_top,bars,4-len(before),starting_cash,before,date,seq,later=False)
            if self.mode != "auction_only":
                self.buy_round(reserve,bars,4-len(self.positions),self.cash,
                               set(self.positions)|attempts,date,seq,later=True)
                keep = set(reserve.head(4).index)
                self.pending_sales |= {sid for sid,origin in self.origins.items() if origin=="late" and sid not in keep}
        value = 0.
        for sid,pos in self.positions.items():
            b = bars.get(sid)
            if b is not None and b.mark_ok and positive(b.close):
                pos.last_mark, pos.last_session = b.close, seq
            value += pos.shares*pos.last_mark
        self.equity = self.cash + (0. if terminal else value)
        if self.cash < 0 or len(self.positions)>4 or set(self.origins)!=set(self.positions):
            raise ValueError("现金或四个仓位未对平")
        self.nav.append(dict(date=date, equity=self.equity, cash=self.cash, marked_equity=self.cash+value,
                             positions=len(self.positions), terminal_inventory=value if terminal else 0.))


def stream(manifest, first_evidence, full_calendar, *, first_day=FIRST, warmup_month="2024-08", require_minute=True):
    dates = manifest["calendar"]
    ordinals = {day:i for i,day in enumerate(full_calendar)}
    first = first_evidence.map(ordinals)
    previous = None
    carry = pd.DataFrame()
    for month, receipt in sorted(manifest["months"].items()):
        if month < warmup_month:
            continue
        path = CACHE/receipt["file"]
        if sha256(path) != receipt["sha256"]:
            raise ValueError("分钟研究分区被修改")
        frame = data_api.read_pinned_parquet(path)
        for c in ("px0935", "high0937", "vwap0937", "shares0937"):
            if c not in frame:
                frame[c] = np.nan
        frame["session"] = frame.trade_date.map(ordinals)
        frame["listed_sessions"] = frame.session - frame.security_id.map(first) + 1
        frame["mark_ok"] = (frame.identity_warning.eq(False) & frame.units_verified.eq(True)
                          & frame.is_suspended.eq(False) & frame.trade_status_native.astype(str).eq("0")).fillna(False)
        bad = frame.auction_price.gt(0) & (frame.auction_price-frame.open).abs().gt(.005)
        if bad.any():
            raise ValueError("竞价成交价与日开盘价不符")
        cols=["security_id", "trade_date", "session", "amount_cny", "auction_amount_cny"]
        history = pd.concat([carry,frame[cols]],ignore_index=True).sort_values(["security_id","trade_date"]).reset_index(drop=True)
        grp = history.groupby("security_id",sort=False)
        history["avg_amount_20d_cny"] = grp.amount_cny.rolling(20,min_periods=20).mean().droplevel(0)
        history["avg_auction_20d_cny"] = grp.auction_amount_cny.rolling(20,min_periods=20).mean().droplevel(0)
        history["complete_auctions"] = history.avg_auction_20d_cny.notna() & history.session.sub(grp.session.shift(19)).eq(19)
        carry = history.loc[history.session.ge(frame.session.max()-18),cols].copy()
        frame = frame.merge(history[["security_id","trade_date","avg_amount_20d_cny","avg_auction_20d_cny","complete_auctions"]],
                            on=["security_id","trade_date"],validate="one_to_one")
        ranked = ranked_pool(frame, legacy=False, salt="quant-capacity-study-v1")
        daily_pools = {day:group.set_index("security_id") for day,group in ranked.groupby("trade_date", sort=False)}
        empty_pool = ranked.iloc[:0].set_index("security_id")
        for day,group in frame.groupby("trade_date",sort=True):
            if day>=first_day:
                if previous is None or (require_minute and not group.vwap0937.gt(0).any()) or day not in dates:
                    raise ValueError("缺少已完成的信号日或执行分钟")
                today = group.set_index("security_id")
                yield day,previous,today
            previous = daily_pools.get(day, empty_pool)


def run(write):
    manifest_file = CACHE/(INPUT_SHA+".json")
    if not manifest_file.exists() and write:
        prepare()
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    if fingerprint(manifest) != INPUT_SHA:
        raise ValueError("分钟研究输入指纹不符")
    settings=load_settings()
    reader=PublicationReader(settings)
    release=reader.json({"path":f"reports/{KIND}/releases/{RELEASE_SHA}.json","sha256":RELEASE_SHA})
    bundle=reader.json(release["inputs"])
    calendar, evidence=listing_evidence(reader,reader.json(bundle["market"]),bundle["months"][-1])
    dates=[d for d in manifest["calendar"] if d>=FIRST]
    books={mode:ReserveAccount(mode) for mode in ("auction_only","retry_four","roll")}
    for index,(day,prior,today) in enumerate(stream(manifest,evidence,sorted(set(calendar)|set(manifest["calendar"])))):
        if day!=dates[index]:
            raise ValueError("开盘后研究的交易日不连续")
        rankings={mode:secondary_list(prior,today,mode) for mode in ("retry_four","roll")}
        # Only holdings, first four, and the first twelve reserve names can receive an order:
        # at most four are held and at most four other names could be blocked by a sale attempt.
        needed=set(prior.head(4).index)
        for p in rankings.values():
            needed.update(p.head(12).index)
        for book in books.values():
            needed.update(book.positions)
        fields=today.loc[today.index.isin(needed),BAR_COLS].copy()
        for col in BAR_COLS[:-2]:
            fields[col]=fields[col].astype("float64")
        fields["is_st"]=~fields.is_st.eq(False).fillna(False)
        bars={r.Index:r for r in fields.itertuples()}
        for mode,book in books.items():
            book.day(day,index,bars,prior,rankings.get(mode),index>=len(dates)-10,index==len(dates)-1)
    if index+1!=len(dates):
        raise ValueError("研究未到末日")
    curves=[]
    traces=[]
    stats={}
    for mode,b in books.items():
        n=pd.DataFrame(b.nav).assign(variant=mode)
        orders=pd.DataFrame(b.orders).assign(variant=mode)
        fills=orders.loc[orders.status.isin(["filled","partial"])]
        pin=orders.loc[orders.side.eq("buy") & orders["round"].eq("09:37")]
        late=fills.loc[fills.side.eq("buy") & fills["round"].eq("09:37")]
        if not fills.empty:
            if fills.participation.max()>.0100000001 or (fills.loc[fills.side.eq("sell"),"entry_day"]>=fills.loc[fills.side.eq("sell"),"date"]).any():
                raise ValueError("存在超参与率或不符合 T+1 的成交")
        equity=np.r_[INITIAL,n.equity.to_numpy()]
        returns=n.equity.pct_change()
        returns.iloc[0]=n.equity.iloc[0]/INITIAL-1
        stats[mode]=dict(net=float(equity[-1]/INITIAL-1),cash_weight=float((n.cash/n.marked_equity).mean()),
                         drawdown=float((equity/np.maximum.accumulate(equity)-1).min()),
                         buys=int(fills.side.eq("buy").sum()),late_orders=len(pin),late_buys=len(late),
                         late_rank_median=None if late.empty else float(late.raw_rank.median()),
                         late_rank_p90=None if late.empty else float(late.raw_rank.quantile(.90)),
                         late_after_four=int(late.raw_rank.gt(4).sum()),fees_slippage=float((fills.fee+fills.slippage).sum()),
                         final_positions=int(n.positions.iloc[-1]),corp_actions=b.corporate_actions,
                         realized_subperiods={"through_2025_08":float((1+returns[n.date.lt('2025-09-01')]).prod()-1),
                                              "since_2025_09":float((1+returns[n.date.ge('2025-09-01')]).prod()-1)})
        curves.append(n)
        traces.append(orders)
    code={f.name:sha256(f) for f in (Path(__file__),HERE/"protocol.md",HERE/"auction_roll.py",
              HERE.parent/"short_term_strategies"/"account.py",HERE.parent/"short_term_strategies"/"inputs.py",
              HERE.parent/"short_term_strategies"/"signals.py")}
    source=dict(inputs=INPUT_SHA,capacity=RELEASE_SHA,code=code,core=release["implementation"])
    result=dict(version=fingerprint(source),start=dates[0],end=dates[-1],days=len(dates),stats=stats)
    print(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False),flush=True)
    if write:
        root=PROJECT_ROOT/"outputs"/"low_amount_roll_down"
        root.mkdir(parents=True,exist_ok=True)
        dest=root/("morning-"+result["version"][:16])
        if not dest.exists():
            with TemporaryDirectory(dir=root) as tmp:
                stage=Path(tmp)/"publish"
                stage.mkdir()
                (stage/"summary.json").write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False),encoding="utf-8")
                (stage/"source.json").write_text(json.dumps(source,ensure_ascii=False,indent=2),encoding="utf-8")
                pd.concat(curves,ignore_index=True).to_csv(stage/"nav.csv.gz",index=False,compression="gzip")
                pd.concat(traces,ignore_index=True).to_csv(stage/"orders.csv.gz",index=False,compression="gzip")
                stage.rename(dest)
        elif json.loads((dest/"summary.json").read_text(encoding="utf-8"))!=result:
            raise ValueError("同一输入的分钟研究结果不一致")
        print(dest)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write",action="store_true")
    run(parser.parse_args().write)
