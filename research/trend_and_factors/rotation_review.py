"""Compare the two-board stock allocation accounts and update the fixed trial family."""

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from sources import OUT, STUDY, json_new, read_json, sha256
from rotation import RULES
from review import WINDOW, capacity_checks, components, key, segment, statistics, validate_price_inputs
from quant_core.research_stats import TrialLedger, benjamini_hochberg_fdr, newey_west_tstat


def review(folder):
    validate_price_inputs()
    rec = read_json(folder / "receipt.json")
    if any(sha256(folder / f) != h for f, h in rec["outputs"].items()):
        raise ValueError("账户不完整")
    nav = pd.read_csv(folder / "nav.csv.gz")
    orders = pd.read_csv(folder / "orders.csv.gz", usecols=["account", "security_id", "side", "gross"])
    h = components(folder / "orders.csv.gz", nav)
    h["gem"] = h.security_id.str.fullmatch(r"30\d{4}\.SZ")
    h.to_csv(folder / "stock_pnl.csv.gz", index=False)
    buys = orders.loc[orders.side.eq("buy") & orders.gross.gt(0)].copy()
    buys["is_gem"] = buys.security_id.str.fullmatch(r"30\d{4}\.SZ")
    if not (buys.is_gem | buys.security_id.str.fullmatch(r"(60[0135]\d{3}\.SH|00[0123]\d{3}\.SZ)")).all():
        raise ValueError("买到范围外证券")
    total = buys.groupby("account").gross.sum()
    gem = buys.loc[buys.is_gem].groupby("account").gross.sum()
    groups = {k: g.sort_values("date") for k, g in nav.groupby("account")}
    stats = {}
    peers = {}
    annual = []
    checks = {}
    for k, g in groups.items():
        _, p, _, rule, capital, stress, arm = k.split("/")
        cap = int(capital)
        if (
            g.date.duplicated().any()
            or len(g) != {"early": 1945, "long": 1412, "recent": 525}[p]
            or g.positions.max() > 10
        ):
            raise ValueError("持仓或交易日验证失败")
        if (
            not np.allclose(cap + (g.sells - g.buys - g.fees).cumsum(), g.cash, rtol=0, atol=0.00001)
            or (g.cash < -0.00001).any()
            or abs(g.equity.iloc[-1] - g.cash.iloc[-1]) > 0.00001
        ):
            raise ValueError("期末资金或逐日现金不符")
        s = statistics(g, cap)
        s["pre_oct24"] = segment(g, "2021-02-02", "2024-09-30", cap)
        s["since_sep25"] = segment(g, "2025-09-01", "2026-12-02", cap)
        if arm == "0":
            rows = h.loc[h.account.eq(k)]
            if abs(rows.net_profit.sum() - (s["last_cash"] - cap)) > 0.00001:
                raise ValueError("证券盈亏不符")
            s["gem_buy_share"] = float(gem.get(k, 0) / total[k]) if k in total else 0.0
            s["gem_profit"] = float(rows.loc[rows.gem, "net_profit"].sum())
            s["winner_cny"] = float(rows.net_profit.max()) if len(rows) else 0.0
            s["securities"] = len(rows)
            if rule == "gem" and s["gem_buy_share"] != 1.0:
                raise ValueError("纯创业板账户范围不符")
            for y in sorted(set(g.date.str[:4])):
                annual.append((k, y, segment(g, y + "-01-01", y + "-12-31", cap)))
        stats[k] = s
    ledger = TrialLedger(OUT / "trials.jsonl")
    prev_ledger = TrialLedger(STUDY / "trials.jsonl")
    already = {e["trial_id"] for e in ledger.load_all(window=WINDOW)}
    ids = {}
    for rule in RULES:
        for p in ("early", "long", "recent"):
            account = key("both", p, rule)
            target = groups[account].set_index("date").equity
            others = (
                [key("both", p, "split")]
                if rule == "rotation"
                else [key("both", p, rule, arm=a) for a in (17, 43, 83)]
            )
            curves = pd.concat([groups[k].set_index("date").equity for k in others], axis=1)
            bench = curves.mean(axis=1)
            if not curves.index.equals(target.index) or curves.isna().any().any():
                raise ValueError("对照日期不相符")
            excess = target.div(target.shift().fillna(100000)) - bench.div(bench.shift().fillna(100000))
            nw = newey_west_tstat(excess, lag=20)
            peers[account] = {
                "total": float(bench.iloc[-1] / 100000 - 1),
                "t": nw.t_stat,
                "p": nw.p_value_two_sided,
                "mean": nw.mean,
                "individual": [float(v / 100000 - 1) for v in curves.iloc[-1]],
            }
            if p == "recent":
                tid = f"both/{rule}/{rec['version']}/{WINDOW}"
                ids[rule] = tid
                if tid not in already:
                    ledger.record(
                        hypothesis_id="both/" + rule,
                        window=WINDOW,
                        horizon=20,
                        nw_tstat=nw.t_stat,
                        p_value=nw.p_value_two_sided,
                        admitted=False,
                        trial_id=tid,
                        notes="追加的股票板块配置对照。",
                    )
    prior = prev_ledger.load_all(window=WINDOW)
    local = ledger.load_all(window=WINDOW)
    last = max(i for i, e in enumerate(local) if e["trial_id"] in ids.values())
    family = {e["trial_id"]: e["p_value"] for e in prior + local[: last + 1]}
    q = benjamini_hochberg_fdr(family)
    for rule in RULES:
        l = stats[key("both", "long", rule)]
        k = key("both", "recent", rule)
        m = stats[k]
        peer = peers[k]
        pv = q[ids[rule]]
        c = dict(
            target=l["cagr"] >= 0.2,
            first_segment=l["pre_oct24"] > 0,
            minute=m["total"] > 0,
            beats_reference=m["total"] > peer["total"] and peer["mean"] > 0,
            both_stress=all(
                stats[key("both", "recent", rule, cap, "stress")]["total"] > 0 for cap in (30000, 100000)
            ),
            corrected=pv <= 0.10,
        )
        checks["both/" + rule] = {
            "pass": all(c.values()),
            "checks": {k: bool(v) for k, v in c.items()},
            "q": pv,
        }
    capacity = capacity_checks(folder)
    pd.DataFrame(annual, columns=["account", "year", "return"]).to_csv(
        folder / "annual.csv", index=False, encoding="utf-8-sig"
    )
    view = {
        "version": rec["version"],
        "accounts": stats,
        "references": peers,
        "checks": checks,
        "family_n": len(q),
        "cumulative_q": q,
        "capacity": capacity,
    }
    path = folder / "outcome.json"
    if not path.exists():
        json_new(path, view)
    elif read_json(path) != view:
        raise ValueError("复算与旧版不符")
    for rule, name in RULES.items():
        s = stats[key("both", "long", rule)]
        m = stats[key("both", "recent", rule)]
        print(
            name,
            f"年化 {s['cagr']:.2%} 回撤 {s['dd']:.2%} 分钟累计 {m['total']:.2%} q={checks['both/' + rule]['q']:.3f}",
        )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("folder", type=Path)
    p.add_argument("--write", action="store_true", required=True)
    review(p.parse_args().folder)
