"""Reconcile cash, report intervals, and test all prespecified accounts as one family."""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from common import RECENT, STUDY, json_new, read_json, sha256
from portfolio import ARMS, NAMES, WEEKLY
from reversal import REVERSAL, REV_WEEKLY
from quant_core.research_stats import TrialLedger, benjamini_hochberg_fdr, newey_west_tstat


def statistics(g, capital):
    equity = g.equity.to_numpy(float)
    peak = np.maximum.accumulate(np.r_[capital, equity])[1:]
    dd = equity / peak - 1
    trough = int(dd.argmin())
    n = (pd.Timestamp(g.date.iloc[-1]) - pd.Timestamp(g.date.iloc[0])).days + 1
    return dict(total=equity[-1] / capital - 1, cagr=(equity[-1] / capital)**(365.2425 / n) - 1,
                dd=float(-dd[trough]), trough=g.date.iloc[trough],
                cash_share=float((g.cash / g.marked_equity).mean()), last_cash=float(g.cash.iloc[-1]),
                terminal_inventory=float(g.marked_equity.iloc[-1] - g.cash.iloc[-1]),
                fees=float(g.fees.sum()), dates=int(len(g)), positions=float(g.positions.mean()),
                buys=float(g.buys.sum()), sells=float(g.sells.sum()),
                auction_qty=int(g.auction_shares.sum()), continuous_qty=int(g.continuous_shares.sum()),
                actions=int(g.action_count.iloc[-1]), omitted_proxy=float(g.positive_entitlement_proxy_cny.iloc[-1]),
                stale_max=float((g.stale_value / g.marked_equity).max()))


def segment(g, start, stop, capital):
    selected = g.loc[g.date.between(start, stop)]
    before = g.equity.loc[g.date < start]
    initial = float(before.iloc[-1]) if len(before) else capital
    return float(selected.equity.iloc[-1] / initial - 1) if len(selected) else None


def components(path, n):
    orders = pd.read_csv(path, keep_default_na=False)
    qty = orders.auction_shares + orders.continuous_shares
    if (qty < 0).any() or (qty > orders.ordered).any() or ((qty > 0) != (orders.gross > 0)).any():
        raise ValueError("委托或成交股数对不上")
    f = orders.loc[qty.gt(0)].copy()
    f["net"] = np.where(f.side.eq("buy"), -f.gross, f.gross) - f.fee
    net = f.groupby(["account", "date"], sort=False).net.sum()
    audit = n.loc[n.account.str.endswith("/0")].set_index(["account", "date"])
    if not np.allclose(net.reindex(audit.index, fill_value=0), audit.sells - audit.buys - audit.fees, atol=1e-6, rtol=0):
        raise ValueError("委托现金流未与每日日终账户核平")
    profits = f.groupby(["account", "security_id"]).net.sum().rename("net_profit").reset_index()
    return profits.sort_values(["account", "net_profit"], ascending=[True, False])


def account_key(phase, rule, mode="day", capital=100000, stress="base", arm=0):
    return f"{phase}/{mode}/{rule}/{capital}/{stress}/{arm}"


def evaluate(folder):
    receipt = read_json(folder / "receipt.json")
    names, weekly = (REVERSAL, REV_WEEKLY) if receipt.get("study") == "reversal" else (NAMES, WEEKLY)
    if receipt.get("study") == "basket":
        names, weekly = {"basket": "低成交额分散十只"}, set()
    for f, h in receipt["files"].items():
        if sha256(folder / f) != h:
            raise ValueError("回测结果哈希不符")
    n = pd.read_csv(folder / "nav.csv.gz")
    if n.duplicated(["account", "date"]).any() or (n.cash < -.000001).any():
        raise ValueError("净值唯一性或现金核对失败")
    pnl = components(folder / "orders.csv.gz", n)
    pnl.to_csv(folder / "profit_by_stock.csv", index=False, encoding="utf-8-sig")
    groups = {k: g.sort_values("date") for k, g in n.groupby("account", sort=False)}
    summary, annual, relative, lag_stats = {}, [], {}, {}
    for k, g in groups.items():
        phase, mode, rule, cap, stress, arm = k.split("/")
        principal = int(cap)
        max_holdings = 10 if rule == "basket" else (4 if rule in weekly else 8)
        if (g.positions > max_holdings).any() or len(g) != receipt["windows"][phase]["days"]:
            raise ValueError("账户仓位或交易日有误")
        cash = principal + (g.sells - g.buys - g.fees).cumsum()
        if not np.allclose(cash, g.cash, atol=1e-5, rtol=0) or abs(g.cash.iloc[-1] - g.equity.iloc[-1]) > 1e-5:
            raise ValueError("期末可取现金不一致")
        s = statistics(g, principal)
        if phase == "long":
            for label, start, stop in (("before_recent", "2021-02-02", "2024-09-30"),
                                       ("since_recent", RECENT, "2026-12-02"),
                                       ("since_sep25", "2025-09-01", "2026-12-02")):
                s[label] = segment(g, start, stop, principal)
        if arm == "0":
            parts = pnl.loc[pnl.account.eq(k)]
            if abs(parts.net_profit.sum() - (s["last_cash"] - principal)) > .0001:
                raise ValueError("逐只股票盈亏与期末现金不符")
            s["names_traded"] = len(parts)
            if len(parts):
                s["largest_winner_cny"] = float(parts.net_profit.iloc[0])
                s["largest_winner_stock"] = str(parts.security_id.iloc[0])
            for year in sorted(set(g.date.str[:4])):
                annual.append(dict(account=k, year=year, start=g.loc[g.date.str.startswith(year), "date"].iloc[0],
                                   end=g.loc[g.date.str.startswith(year), "date"].iloc[-1],
                                   net_return=segment(g, year + "-01-01", year + "-12-31", principal)))
        summary[k] = s
    for rule in names:
        for phase, mode in (("recent", "minute"), ("long", "day"), ("early", "day")):
            key = account_key(phase, rule, mode)
            if key not in groups:
                continue
            navs = [groups[account_key(phase, rule, mode, arm=a)].set_index("date").equity for a in ARMS]
            peer_equity = pd.concat(navs[1:], axis=1).mean(axis=1)
            def daily(s):
                return s.div(s.shift().fillna(100000)).sub(1)
            excess = daily(navs[0]) - daily(peer_equity)
            nw = newey_west_tstat(excess, lag=20)
            relative[key] = dict(mean_peer_total=float(peer_equity.iloc[-1] / 100000 - 1),
                                 peer_ends=[float(x.iloc[-1] / 100000 - 1) for x in navs[1:]],
                                 daily_excess_mean=nw.mean, nw_t=nw.t_stat, p=nw.p_value_two_sided, days=nw.n_obs)
            if phase == "recent":
                lag_stats[rule] = nw
    window = "minute_net_daily_vs_matched_2024-10-08_2026-12-02"
    ledger = TrialLedger(STUDY / "trials.jsonl")
    entries = {e["trial_id"] for e in ledger.load_all(window=window)}
    ids = {rule: f"{rule}/{receipt['version']}/{window}" for rule in names}
    for rule, nw in lag_stats.items():
        if ids[rule] not in entries:
            ledger.record(hypothesis_id=rule, trial_id=ids[rule], window=window, horizon=5 if rule in weekly else 20,
                          nw_tstat=nw.t_stat, p_value=nw.p_value_two_sided, admitted=False,
                          notes="本条记录原始检验。通过与否见版本 summary.json。")
    records = ledger.load_all(window=window)
    end = max(i for i, e in enumerate(records) if e['trial_id'] in ids.values())
    cumulative = benjamini_hochberg_fdr({e['trial_id']: e['p_value'] for e in records[:end+1]})
    trials = len(cumulative)
    q6 = benjamini_hochberg_fdr({r: nw.p_value_two_sided for r, nw in lag_stats.items()})
    decision = {}
    for rule in names:
        long = summary[account_key("long", rule)]
        recent = account_key("recent", rule, "minute")
        rank = relative[recent]
        q = cumulative[ids[rule]]
        checks = dict(high_cagr=long["cagr"] >= .20, positive_early_split=long["before_recent"] > 0,
                      positive_minute=summary[recent]["total"] > 0,
                      beats_peers=summary[recent]["total"] > rank["mean_peer_total"],
                      positive_daily_excess=rank["daily_excess_mean"] > 0,
                      stress_both=all(summary[account_key("recent", rule, "minute", cap, "stress")]["total"] > 0
                                      for cap in (30000, 100000)), corrected=q <= .10)
        decision[rule] = dict(checks={k: bool(v) for k, v in checks.items()}, pass_all=all(checks.values()),
                              q=q, q_six=q6[rule])
    pd.DataFrame(annual).to_csv(folder / "annual.csv", index=False, encoding="utf-8-sig")
    data = dict(windows=receipt["windows"], accounts=summary, peers=relative, decisions=decision, n_trials=trials)
    path = folder / "summary.json"
    if path.exists():
        if read_json(path) != data:
            raise ValueError("与既有评估结果不符")
    else:
        json_new(path, data)
    for rule, d in decision.items():
        l, m = summary[account_key("long", rule)], summary[account_key("recent", rule, "minute")]
        print(names[rule], f"年化 {l['cagr']:.2%}、回撤 {l['dd']:.2%}、分钟累计 {m['total']:.2%}、q={d['q']:.3f}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--write", required=True, action="store_true")
    evaluate(parser.parse_args().folder)
