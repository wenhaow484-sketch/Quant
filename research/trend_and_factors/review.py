"""Reconcile funded accounts and evaluate the frozen stock strategy family."""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from sources import BASE, OUT, STUDY, fingerprint, json_new, read_frame, read_json, sha256
from signals import FACTORS, NAMES, TIMING
from portfolio import ARMS
from evaluate import components, segment, statistics
from quant_core.research_stats import (
    TrialLedger,
    benjamini_hochberg_fdr,
    newey_west_tstat,
    validate_economic_formula,
)

WINDOW = "minute_net_daily_vs_matched_2024-10-08_2026-12-02"


def key(scope, phase, rule, cap=100000, stress="base", arm=0):
    mode = "minute" if phase == "recent" else "day"
    return f"{scope}/{phase}/{mode}/{rule}/{cap}/{stress}/{arm}"


def validate_price_inputs():
    # The simulation chains each day's close / ex-rights reference price. Ratios on a
    # consistently adjusted price chain have the same units and time-window boundaries.
    daily_log_return = "log(close_post / lag(close_post, 1))"
    volatility = f"rolling_std({daily_log_return}, 60)"
    for formula in (
        "-rolling_mean(amount_cny, 20)",
        "log(close_post / lag(close_post, 120))",
        "log(close_post / lag(close_post, 20))",
        volatility,
        f"log(lag(close_post, 20) / lag(close_post, 120)) / {volatility}",
        f"log(close_post / lag(close_post, 120)) / {volatility}",
        "close_post / lag(rolling_max(close_post, 55), 1)",
        "close_post / lag(rolling_min(close_post, 20), 1)",
    ):
        validate_economic_formula(formula)


def capacity_checks(folder):
    from run import pins

    paths = pins()["daily"]
    manifests = [read_json(p) for p in paths]
    o = pd.read_csv(
        folder / "orders.csv.gz",
        usecols=["date", "account", "security_id", "auction_shares", "continuous_shares"],
    )
    o["filled"] = o.auction_shares + o.continuous_shares
    o = o.loc[o.filled.gt(0)]
    parts = []
    for month, orders in o.groupby(o.date.str[:7], sort=True):
        use = ["security_id", "trade_date", "volume_shares"]
        quotes = pd.concat(
            [read_frame(path.parent, m["months"][month], use) for path, m in zip(paths, manifests)]
        )
        orders = orders.merge(
            quotes.rename(columns={"trade_date": "date"}),
            on=["security_id", "date"],
            how="left",
            validate="many_to_one",
        )
        if orders.volume_shares.isna().any() or orders.volume_shares.le(0).any():
            raise ValueError("成交的股日缺少总量")
        share = orders.filled / orders.volume_shares
        parts.append(
            orders[["account"]].assign(
                fills=1,
                large=share.gt(0.01000001).astype(int),
                over_day=share.gt(1.00000001).astype(int),
                max_share=share,
            )
        )
    out = (
        pd.concat(parts)
        .groupby("account")
        .agg({"fills": "sum", "large": "sum", "over_day": "sum", "max_share": "max"})
    )
    return {
        k: {
            "fills": int(v.fills),
            "large": int(v.large),
            "over_day": int(v.over_day),
            "max_share": float(v.max_share),
        }
        for k, v in out.iterrows()
    }


def review(folder):
    validate_price_inputs()
    doc = read_json(folder / "receipt.json")
    if any(sha256(folder / f) != h for f, h in doc["outputs"].items()):
        raise ValueError("行情回放账本哈希不一致")
    nav = pd.read_csv(folder / "nav.csv.gz")
    if nav.duplicated(["account", "date"]).any():
        raise ValueError("重复账户日记录")
    groups = {k: g.sort_values("date") for k, g in nav.groupby("account")}
    metrics, peers, years, pvals = {}, {}, [], {}
    holdings = components(folder / "orders.csv.gz", nav)
    holdings["board"] = np.where(holdings.security_id.str.fullmatch(r"30\d{4}\.SZ"), "创业板", "主板")
    holdings.to_csv(folder / "stock_pnl.csv.gz", index=False)
    cashflows = pd.read_csv(folder / "orders.csv.gz", usecols=["account", "security_id", "side", "gross"])
    cashflows = cashflows.loc[cashflows.side.eq("buy") & cashflows.gross.gt(0)]
    is_growth = cashflows.security_id.str.fullmatch(r"30\d{4}\.SZ")
    allowed = is_growth | cashflows.security_id.str.fullmatch(r"(60[0135]\d{3}\.SH|00[0123]\d{3}\.SZ)")
    if not allowed.all() or (cashflows.account.str.startswith("main/") & is_growth).any():
        raise ValueError("订单超出指定股票板块")
    raw_amt = cashflows.groupby("account").gross.sum()
    gem_amt = cashflows.loc[is_growth].groupby("account").gross.sum()
    window_len = {(w["scope"], w["phase"]): w["days"] for w in doc["windows"]}
    for k, g in groups.items():
        scope, phase, _, rule, cap, stress, arm = k.split("/")
        cap = int(cap)
        cash = cap + (g.sells - g.buys - g.fees).cumsum()
        if (
            not np.allclose(cash, g.cash, atol=0.00001, rtol=0)
            or len(g) != window_len[scope, phase]
            or (g.cash < -1e-7).any()
            or (g.positions > 10).any()
            or not np.isclose(g.equity.iloc[-1], g.cash.iloc[-1])
        ):
            raise ValueError("逐日资金或期末清算不符 " + k)
        stat = statistics(g, cap)
        stat["since_sep25"] = segment(g, "2025-09-01", "2026-12-02", cap)
        stat["pre_oct24"] = segment(g, "2021-02-02", "2024-09-30", cap)
        if arm == "0":
            h = holdings.loc[holdings.account.eq(k)]
            if abs(h.net_profit.sum() - (stat["last_cash"] - cap)) > 0.0001:
                raise ValueError("个股盈亏与现金不符")
            stat["gem_buy_share"] = float(gem_amt.get(k, 0) / raw_amt[k]) if k in raw_amt else 0.0
            stat["gem_profit"] = float(h.loc[h.board.eq("创业板"), "net_profit"].sum())
            stat["winner_cny"] = float(h.net_profit.max()) if len(h) else 0.0
            stat["securities"] = len(h)
            for year in sorted(set(g.date.str[:4])):
                years.append((k, year, segment(g, year + "-01-01", year + "-12-31", cap)))
        metrics[k] = stat

    old = pd.read_csv(BASE / "nav.csv.gz")
    for k, g in old.groupby("account"):
        if "main/" + k not in groups:
            continue
        a = groups["main/" + k].set_index("date")
        b = g.set_index("date").sort_index()
        fields = [
            "equity",
            "cash",
            "buys",
            "sells",
            "fees",
            "positions",
            "auction_shares",
            "continuous_shares",
        ]
        if not a.index.equals(b.index) or not np.allclose(a[fields], b[fields], atol=0.00002, rtol=0):
            raise ValueError("主板原组合未能逐日复现 " + k)
    for scope in ("main", "both"):
        for phase in ("early", "long", "recent"):
            for rule in NAMES:
                k = key(scope, phase, rule)
                if k not in groups:
                    continue

                def equity(account):
                    return groups[account].set_index("date").equity

                controls = (
                    [equity(key(scope, phase, "basket"))]
                    if rule in TIMING
                    else [equity(key(scope, phase, rule, arm=s)) for s in ARMS[1:]]
                )
                ref = pd.concat(controls, axis=1).mean(axis=1)
                target = equity(k)
                if ref.isna().any() or not ref.index.equals(target.index):
                    raise ValueError("对照区间不符")
                delta = target.div(target.shift().fillna(100000)) - ref.div(ref.shift().fillna(100000))
                nw = newey_west_tstat(delta, lag=20)
                peers[k] = dict(
                    total=float(ref.iloc[-1] / 100000 - 1),
                    individual=[float(v.iloc[-1] / 100000 - 1) for v in controls],
                    t=nw.t_stat,
                    p=nw.p_value_two_sided,
                    mean=nw.mean,
                    days=nw.n_obs,
                )
                if phase == "recent":
                    pvals[scope, rule] = nw.p_value_two_sided

    prev = TrialLedger(STUDY / "trials.jsonl").load_all(window=WINDOW)
    prior = {e["trial_id"]: e["p_value"] for e in prev}
    dup = next(e for e in prev if e["trial_id"].startswith("basket/b4e5e93396de174b/"))
    if abs(dup["p_value"] - pvals["main", "basket"]) > 1e-8:
        raise ValueError("相同样本的基准统计不符")
    ledger = TrialLedger(OUT / "trials.jsonl")
    ids = {}
    known = {e["trial_id"] for e in ledger.load_all(window=WINDOW)}
    for (scope, rule), pv in pvals.items():
        tid = f"{scope}/{rule}/{doc['version']}/{WINDOW}"
        if (scope, rule) == ("main", "basket"):
            ids[scope, rule] = dup["trial_id"]
            continue
        ids[scope, rule] = tid
        if tid not in known:
            ledger.record(
                hypothesis_id=scope + "/" + rule,
                window=WINDOW,
                horizon=5 if rule == "breakout" else 20,
                nw_tstat=peers[key(scope, "recent", rule)]["t"],
                p_value=pv,
                admitted=False,
                trial_id=tid,
                notes="固定规则历史检验，判据及结果见版本 outcome.json。",
            )
    local = ledger.load_all(window=WINDOW)
    stop = max(i for i, e in enumerate(local) if e["trial_id"] in ids.values())
    family = {**prior, **{e["trial_id"]: e["p_value"] for e in local[: stop + 1]}}
    qvals = benjamini_hochberg_fdr(family)
    decision = {}
    for (scope, rule), tid in ids.items():
        l = metrics[key(scope, "long", rule)]
        k = key(scope, "recent", rule)
        m = metrics[k]
        pr = peers[k]
        c = dict(
            target=l["cagr"] >= 0.20,
            first_segment=l["pre_oct24"] > 0,
            minute=m["total"] > 0,
            beats_reference=m["total"] > pr["total"] and pr["mean"] > 0,
            both_stress=all(
                metrics[key(scope, "recent", rule, cap, "stress")]["total"] > 0 for cap in (30000, 100000)
            ),
            corrected=qvals[tid] <= 0.10,
        )
        decision[scope + "/" + rule] = {
            "pass": all(c.values()),
            "checks": {a: bool(v) for a, v in c.items()},
            "q": qvals[tid],
        }
    pd.DataFrame(years, columns=["account", "year", "return"]).to_csv(
        folder / "annual.csv", index=False, encoding="utf-8-sig"
    )
    ic = pd.read_csv(folder / "ic.csv")
    correlations = {}
    for (s, r), g in ic.groupby(["scope", "rule"]):
        k = s + "/" + r
        correlations[k] = {"coverage": float(g.labeled.sum() / g.candidates.sum())}
        for col in ("raw_ic", "neutral_ic"):
            nw = newey_west_tstat(g[col], lag=4 if r == "breakout" else 1)
            correlations[k][col] = dict(mean=nw.mean, t=nw.t_stat, p=nw.p_value_two_sided, n=nw.n_obs)
    for name in ("raw_ic", "neutral_ic"):
        corrq = benjamini_hochberg_fdr({k: v[name]["p"] for k, v in correlations.items()})
        for k, v in correlations.items():
            v[name]["q"] = corrq[k]
    capacity = capacity_checks(folder)
    outcome = {
        "version": doc["version"],
        "accounts": metrics,
        "references": peers,
        "checks": decision,
        "factor_ic": correlations,
        "capacity": capacity,
        "family_n": len(family),
        "family_sha": fingerprint(family),
        "prior_ledger_sha": sha256(STUDY / "trials.jsonl"),
        "validation": "逐日现金、分股盈亏、委托、允许板块及原主板基准已核对",
    }
    dest = folder / "outcome.json"
    if not dest.exists():
        json_new(dest, outcome)
    elif read_json(dest) != outcome:
        raise ValueError("旧评估与复算不符")
    for rule in NAMES:
        l = metrics[key("both", "long", rule)]
        m = metrics[key("both", "recent", rule)]
        print(
            NAMES[rule],
            f"年化 {l['cagr']:.2%} 回撤 {l['dd']:.2%} 分钟累计 {m['total']:.2%} q {decision['both/' + rule]['q']:.3f}",
        )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("folder", type=Path)
    p.add_argument("--write", required=True, action="store_true")
    review(p.parse_args().folder)
