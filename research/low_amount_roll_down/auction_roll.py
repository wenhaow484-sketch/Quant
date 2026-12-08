"""Replay low-amount portfolios after screening proposed opening orders for capacity."""
from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "src"))
sys.path.insert(0, str(HERE.parent / "short_term_strategies"))
from quant_core import data_api
from quant_core.capacity_inputs import KIND, listed_sessions, listing_evidence
from quant_core.capacity_portfolio import PortfolioConfig, _identity_tie_score, simulate_capacity_portfolio
from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.lake import parquet_new, sha256
from quant_core.published_experiments import PublicationReader
from quant_core.research_stats import newey_west_tstat
from quant_core.universe_rules import UniverseFilterConfig, eligible_universe
from inputs import fingerprint
from recheck_top4 import ACCOUNT, FLAGS, KEYS, RELEASE_SHA, describe


@dataclass(frozen=True)
class Variant:
    name: str
    threshold: float | None = 25_000
    keep: int = 4
    decile: bool = False
    legacy: bool = False
    regime: str = "strict"


VARIANTS = (
    Variant("old20", None, legacy=True, regime="published"),
    Variant("old1", None, legacy=True), Variant("matched_top4", None),
    Variant("one_lot", 0), Variant("half_slot", 12_500), Variant("whole_slot"),
    Variant("hold_eight", keep=8), Variant("low_decile", decile=True),
    Variant("whole20", regime="published"), Variant("stress", regime="stress"),
)
BASE_POOL = UniverseFilterConfig(min_listed_sessions=0, min_avg_amount_20d_cny=None)
NEW_POOL = UniverseFilterConfig(min_listed_sessions=60, min_avg_amount_20d_cny=1_000_000)
BAR_COLUMNS = [*KEYS, *FLAGS, "open", "close", "open_post", "close_post", "post_chain", "amount_cny",
               "avg_amount_20d_cny", "avg_auction_20d_cny", "auction_amount_cny", "auction_verified", "prev_close"]


def config_for(original, variant):
    if variant.regime == "published":
        return replace(original, name=variant.name, score_col="selection", hold_rank_buffer=variant.keep)
    rate = .005 if variant.regime == "stress" else .01
    return replace(original, name=variant.name, score_col="selection", hold_rank_buffer=variant.keep,
                   daily_cap_rate=.001, causal_auction_cap_rate=rate, execution_auction_cap_rate=rate,
                   commission_rate=.0003, base_slippage_rate=.002 if variant.regime == "stress" else .001)


def features(settings, reader, bundle):
    market = reader.json(bundle["market"])
    months = bundle["months"]
    calendar, first_day = listing_evidence(reader, market, months[-1])
    carry = pd.DataFrame()
    for month in months:
        frame = data_api.read_pinned_parquet(reader.file(market["months"][month]["data"]),
                    columns=[*KEYS, *FLAGS, "open", "close", "open_post", "close_post", "post_chain", "amount_cny"])
        frame["trade_date"] = pd.to_datetime(frame.trade_date).dt.strftime("%Y-%m-%d")
        refs = {day: ref for day, ref in bundle["auction"].items() if day.startswith(month)}
        auctions = data_api.read_pinned_auction_capacity(settings, refs)
        frame = frame.merge(auctions, on=KEYS, how="left", validate="one_to_one")
        frame["auction_verified"] = frame.auction_verified.eq(True)
        frame["session"] = calendar.get_indexer(frame.trade_date)
        frame["listed_sessions"] = listed_sessions(frame, calendar, first_day)
        history_cols = [*KEYS, "session", "amount_cny", "auction_amount_cny", "close"]
        hist = pd.concat([carry, frame[history_cols]], ignore_index=True).sort_values(KEYS).reset_index(drop=True)
        carry = hist.groupby("security_id", sort=False).tail(19)[history_cols].copy()
        grp = hist.groupby("security_id", sort=False)
        daily = grp["amount_cny"].rolling(20, min_periods=20)
        auction = grp["auction_amount_cny"].rolling(20, min_periods=5)
        hist["avg_amount_20d_cny"] = daily.mean().droplevel(0)
        hist["avg_auction_20d_cny"] = auction.mean().droplevel(0)
        hist["complete_auctions"] = auction.count().droplevel(0).eq(20) & hist.session.sub(grp.session.shift(19)).eq(19)
        hist["prev_close"] = grp.close.shift(1)
        frame = frame.merge(hist[[*KEYS,"avg_amount_20d_cny","avg_auction_20d_cny","complete_auctions","prev_close"]],
                            on=KEYS, validate="one_to_one")
        if month != months[0]:
            yield month, frame


def ranked_pool(frame, *, legacy, salt):
    if legacy:
        mask = eligible_universe(frame, BASE_POOL) & frame.avg_amount_20d_cny.gt(0)
    else:
        mask = eligible_universe(frame, NEW_POOL) & frame.complete_auctions & frame.close.gt(0)
    p = frame.loc[mask, [*KEYS, "stock_code", "close", "avg_amount_20d_cny", "avg_auction_20d_cny"]].copy()
    # The original engine scores -log(mean amount). Exact ties use the published identity hash.
    p["low_amount"] = -np.log(p.avg_amount_20d_cny)
    ties = p.duplicated(["trade_date","low_amount"], keep=False)
    p["tie"] = 0.
    p.loc[ties, "tie"] = [_identity_tie_score(d, s, salt) for d,s in p.loc[ties, ["trade_date","security_id"]].itertuples(index=False, name=None)]
    p = p.sort_values(["trade_date","low_amount","tie","security_id"], ascending=[True,False,False,True])
    by_day = p.groupby("trade_date", sort=False)
    p["raw_rank"] = by_day.cumcount() + 1
    p["pool_size"] = by_day.security_id.transform("size")
    return p


def select_orders(pool, variant, cfg):
    p = pool
    if variant.threshold is not None:
        amount = np.minimum(p.avg_amount_20d_cny*cfg.daily_cap_rate, p.avg_auction_20d_cny*cfg.causal_auction_cap_rate)
        buy_limit = np.floor(p.close*cfg.buy_cap_multiple*100+1e-8)/100
        lot = np.where(p.stock_code.str.startswith("688"), 200, 100)
        can_buy = amount.ge(np.maximum(variant.threshold, buy_limit*lot)) & buy_limit.gt(0)
        if variant.decile:
            can_buy &= p.raw_rank.le(np.floor(p.pool_size*.10))
        p = p.loc[can_buy]
    out = p.groupby("trade_date", sort=False).head(variant.keep)[[*KEYS,"raw_rank","pool_size"]].copy()
    out["selection"] = -(out.groupby("trade_date", sort=False).cumcount()+1)
    return out


def simulate(variant, cfg, schedule, files):
    ids = set(schedule.security_id)
    pieces = []
    for file in files:
        df = data_api.read_pinned_parquet(file)
        # A real inactive row retains a market date when none of the possible holdings is present.
        sentinels = df.groupby("trade_date",sort=False).head(1).index
        pieces.append(df.loc[df.security_id.isin(ids) | df.index.isin(sentinels)])
    panel = pd.concat(pieces, ignore_index=True).merge(schedule, on=KEYS, how="left", validate="one_to_one")
    res = simulate_capacity_portfolio(panel, cfg)
    orders = res["orders"].merge(schedule.rename(columns={"trade_date":"signal_date"}),
                                 on=["signal_date","security_id"], how="left", validate="many_to_one")
    filled = orders.loc[orders.status.eq("simulated")]
    buys = filled.loc[filled.side.eq("buy")]
    assert buys.raw_rank.notna().all() and filled.auction_amount_share.max() <= cfg.execution_auction_cap_rate+1e-9
    assert res["nav"].positions.max() <= 4 and res["nav"].cash.min() >= 0
    summary = describe(res, cfg.initial_cash)
    summary.update(raw_rank_median=float(buys.raw_rank.median()), raw_rank_p90=float(buys.raw_rank.quantile(.90)),
                   raw_rank_max=int(buys.raw_rank.max()), fraction_after_four=float(buys.raw_rank.gt(4).mean()),
                   fraction_outside_decile=float(buys.raw_rank.gt(np.floor(buys.pool_size*.10)).mean()),
                   buy_orders=int(orders.side.eq("buy").sum()), total_costs=res["summary"]["total_costs_cny"],
                   turnover=res["summary"]["gross_turnover_x"], final_positions=int(res["nav"].positions.iloc[-1]),
                   max_auction_share=float(filled.auction_amount_share.max()),
                   final_stale_value=float(res["nav"].stale_value.iloc[-1]))
    if variant.name in ("matched_top4", "whole_slot"):
        last_ten = sorted(panel.trade_date.unique())[-11:]
        panel.loc[panel.trade_date.isin(last_ten), "selection"] = np.nan
        exit_nav = simulate_capacity_portfolio(panel, cfg)["nav"].iloc[-1]
        summary.update(liquidation_cash_net=float(exit_nav.cash/cfg.initial_cash-1),
                       liquidation_positions=int(exit_nav.positions))
    print(variant.name, round(summary["net_return"],4), round(summary["cash_weight"],4), flush=True)
    return summary, res["nav"].assign(variant=variant.name), orders.assign(variant=variant.name)


def run():
    settings = load_settings()
    reader = PublicationReader(settings)
    release = reader.json({"path":f"reports/{KIND}/releases/{RELEASE_SHA}.json", "sha256":RELEASE_SHA})
    original = PortfolioConfig(**next(x for x in release["configurations"] if x["name"]==ACCOUNT))
    cfgs = {v.name:config_for(original,v) for v in VARIANTS}
    schedules = {v.name:[] for v in VARIANTS}
    root = PROJECT_ROOT/"outputs"/"low_amount_roll_down"
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=PROJECT_ROOT/".tmp") as tmp:
        files = []
        for month,frame in features(settings, reader, reader.json(release["inputs"])):
            pools = {legacy:ranked_pool(frame, legacy=legacy, salt=original.tie_salt) for legacy in (False,True)}
            for v in VARIANTS:
                schedules[v.name].append(select_orders(pools[v.legacy], v, cfgs[v.name]))
            file = Path(tmp)/(month+".parquet")
            parquet_new(frame[BAR_COLUMNS], file)
            files.append(file)
        print("Monthly rankings ready",len(files),flush=True)
        metrics, curves, traces = {}, [], []
        for v in VARIANTS:
            s, nav, orders = simulate(v,cfgs[v.name],pd.concat(schedules[v.name],ignore_index=True),files)
            metrics[v.name] = s
            curves.append(nav)
            traces.append(orders)
    nav = pd.concat(curves,ignore_index=True)
    base = nav.pivot(index="date",columns="variant",values="equity").sort_index()
    published = pd.DataFrame(release["nav_curves"][ACCOUNT]).set_index("date").nav
    if not base.index.equals(published.index) or (base.old20/original.initial_cash-published).abs().max()>0.00000501:
        raise ValueError("未重现所有发布日期净值")
    if abs(metrics["old1"]["net_return"]-.005876)>1e-6 or metrics["old1"]["buys"]!=20:
        raise ValueError("未重现上轮 1% 账户")
    ret = base/base.shift(1,fill_value=original.initial_cash)-1
    delta = ret.whole_slot-ret.matched_top4
    nw = newey_west_tstat(delta,lag=10)
    source = {"release":RELEASE_SHA,"input":release["inputs"],"code":sha256(Path(__file__)),
              "protocol":sha256(HERE/"protocol.md"),"core":release["implementation"],
              "loaded_core":{f:sha256(PROJECT_ROOT/"src"/"quant_core"/f) for f in release["implementation"]},
              "recheck":sha256(HERE.parent/"short_term_strategies"/"recheck_top4.py")}
    version = fingerprint(source)
    result = dict(version=version,start=base.index[0],end=base.index[-1],days=len(base),metrics=metrics,
                  primary_mean_excess_bp=float(delta.mean()*10000),primary_t=nw.t_stat,primary_p=nw.p_value_two_sided)
    dest = root/("auction-"+version[:16])
    payload=json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False)
    if not dest.exists():
        with TemporaryDirectory(dir=root) as tmp:
            stage=Path(tmp)/"publish"
            stage.mkdir()
            (stage/"summary.json").write_text(payload,encoding="utf-8")
            (stage/"source.json").write_text(json.dumps(source,ensure_ascii=False,indent=2),encoding="utf-8")
            nav.to_csv(stage/"nav.csv.gz",index=False,compression="gzip")
            pd.concat(traces,ignore_index=True).to_csv(stage/"orders.csv.gz",index=False,compression="gzip")
            stage.rename(dest)
    elif (dest/"summary.json").read_text(encoding="utf-8")!=payload:
        raise ValueError("同一研究版本两次结果不一致")
    print(dest,flush=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write",action="store_true",required=True,help="写入本地研究结果与临时排序文件")
    parser.parse_args()
    run()
