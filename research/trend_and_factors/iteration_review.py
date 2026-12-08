"""Audit capital accounting and compare each frozen improvement against its exact parent."""

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from sources import HERE, OLD, OUT, STUDY, json_new, read_frame, read_json, sha256
from iteration import MAIN_STUDY, PRIOR, RULES
from review import WINDOW, capacity_checks, components, segment, statistics
from run import pins
from quant_core.research_stats import TrialLedger, benjamini_hochberg_fdr, newey_west_tstat


CAPITALS = (30000, 100000)
NEW = [rule for rule in RULES if rule != "split"]


def account(phase, rule, cap, stress="base"):
    mode = "day" if phase in ("early", "long") else "minute"
    return f"both/{phase}/{mode}/{rule}/{cap}/{stress}/0"


def daily_returns(frame, capital):
    equity = frame.set_index("date").equity
    return equity / equity.shift().fillna(capital) - 1


def audit_baseline(nav):
    old = pd.read_csv(PRIOR / "nav.csv.gz")
    old = old.loc[old.account.str.contains("/split/") & old.account.str.endswith("/0")]
    fields = list(old.columns[2:])
    old = old.set_index(["account", "date"]).sort_index()
    current = nav.set_index(["account", "date"]).reindex(old.index)
    if not np.allclose(old[fields], current[fields], rtol=0, atol=0.00002):
        raise ValueError("原各半组合未能逐日复现")
    return len(old)


def traded_boards(filled):
    # Permanent security IDs can differ from the exchange code displayed on the order date.
    paths = pins()["daily"]
    manifests = [read_json(p)["months"] for p in paths]
    mapped = []
    unique = filled[["date", "security_id"]].drop_duplicates()
    for month, keys in unique.groupby(unique.date.str[:7]):
        quotes = pd.concat(
            [
                read_frame(p.parent, m[month], ["trade_date", "security_id", "stock_code"])
                for p, m in zip(paths, manifests)
            ]
        ).rename(columns={"trade_date": "date"})
        mapped.append(keys.merge(quotes, on=["date", "security_id"], how="left", validate="one_to_one"))
    codes = pd.concat(mapped, ignore_index=True)
    if not codes.stock_code.str.fullmatch(
        r"(30\d{4}\.SZ|60[0135]\d{3}\.SH|00[0123]\d{3}\.SZ)", na=False
    ).all():
        raise ValueError("交易范围存在未核准的历史证券代码")
    return filled.merge(codes, on=["date", "security_id"], validate="many_to_one")


def account_metrics(folder, nav, windows):
    profits = components(folder / "orders.csv.gz", nav)
    trades = pd.read_csv(
        folder / "orders.csv.gz", usecols=["account", "date", "side", "security_id", "gross"]
    )
    filled = traded_boards(trades.loc[trades.gross.gt(0)])
    buys = filled.loc[filled.side.eq("buy")].copy()
    buys["gem_buy"] = buys.gross.where(buys.stock_code.str.startswith("30"), 0.0)
    buying = buys.groupby("account")[["gross", "gem_buy"]].sum()
    parts = {k: g for k, g in profits.groupby("account")}
    groups = {k: g.sort_values("date") for k, g in nav.groupby("account")}
    metrics = {}
    annual = []
    for name, g in groups.items():
        _, phase, _, _, capital, _, _ = name.split("/")
        cap = int(capital)
        w = windows[phase]
        if (
            list(g.date.iloc[[0, -1]]) != [w["first"], w["last"]]
            or len(g) != w["days"]
            or g.date.duplicated().any()
        ):
            raise ValueError("账户时间轴错误 " + name)
        if g.cash.min() < -0.00001 or g.positions.max() > 10 or g.positions.min() < 0:
            raise ValueError("现金或名额透支 " + name)
        if not np.allclose(cap + (g.sells - g.buys - g.fees).cumsum(), g.cash, rtol=0, atol=0.00002):
            raise ValueError("逐日现金不平 " + name)
        h = parts.get(name, profits.iloc[:0])
        if (
            abs(h.net_profit.sum() - g.cash.iloc[-1] + cap) > 0.00002
            or abs(g.cash.iloc[-1] - g.equity.iloc[-1]) > 0.00002
        ):
            raise ValueError("期末现金及个股盈亏不平 " + name)
        stats = statistics(g, cap)
        ret = daily_returns(g, cap)
        risk = ret.std(ddof=1)
        amt = buying.loc[name] if name in buying.index else None
        stats.update(
            sharpe=float(np.sqrt(252) * ret.mean() / risk) if risk > 0 else None,
            calmar=float(stats["cagr"] / stats["dd"]) if stats["dd"] > 0 else None,
            turnover=float(((g.buys + g.sells) / (2 * g.marked_equity.shift().fillna(cap))).mean() * 252),
            winner=float(h.net_profit.max()) if len(h) else 0.0,
            winner_id=str(h.loc[h.net_profit.idxmax(), "security_id"]) if len(h) else None,
            gem_buy_share=float(amt.gem_buy / amt.gross) if amt is not None else 0.0,
            equities=len(h),
            pre_minutes=segment(g, "2021-02-02", "2024-09-30", cap),
            since_sep25=segment(g, "2025-09-01", "2026-12-02", cap),
        )
        metrics[name] = stats
        if phase in ("long", "recent", "early"):
            for year in sorted(set(g.date.str[:4])):
                annual.append((name, year, segment(g, year + "-01-01", year + "-12-31", cap)))
    profits.to_csv(folder / "stock_pnl.csv.gz", index=False, compression={"method": "gzip", "mtime": 0})
    pd.DataFrame(annual, columns=["account", "year", "net_return"]).to_csv(folder / "annual.csv", index=False)
    return groups, metrics


def cumulative_tests(groups, version):
    prior = TrialLedger(STUDY / "trials.jsonl").load_all(window=WINDOW)
    ledger = TrialLedger(OUT / "trials.jsonl")
    existing = {e["trial_id"] for e in ledger.load_all(window=WINDOW)}
    results = {}
    ids = {}
    for cap in CAPITALS:
        base = daily_returns(groups[account("recent", "split", cap)], cap)
        for rule in NEW:
            r = daily_returns(groups[account("recent", rule, cap)], cap)
            if not r.index.equals(base.index):
                raise ValueError("比较日期不齐")
            excess = r - base
            nw = newey_west_tstat(excess, lag=20)
            tid = f"split_iteration/{rule}/{cap}/{version}/{WINDOW}"
            if tid not in existing:
                ledger.record(
                    hypothesis_id=f"split_iteration/{rule}/{cap}",
                    window=WINDOW,
                    horizon=20,
                    nw_tstat=nw.t_stat,
                    p_value=nw.p_value_two_sided,
                    admitted=False,
                    trial_id=tid,
                    notes="两板各半同本金配对比较，七种固定改法和两种本金全部计入。",
                )
            ids[rule, cap] = tid
            results[f"{rule}/{cap}"] = {
                "mean": nw.mean,
                "t": nw.t_stat,
                "p": nw.p_value_two_sided,
                "low": nw.mean - 1.96 * nw.se,
                "high": nw.mean + 1.96 * nw.se,
            }
    local = ledger.load_all(window=WINDOW)
    stop = max(i for i, row in enumerate(local) if row["trial_id"] in ids.values())
    pvals = {row["trial_id"]: row["p_value"] for row in prior + local[: stop + 1]}
    if not set(read_json(PRIOR / "outcome.json")["cumulative_q"]).issubset(pvals):
        raise ValueError("累计试验漏记历史项目")
    q = benjamini_hochberg_fdr(pvals)
    for (rule, cap), tid in ids.items():
        results[f"{rule}/{cap}"]["q"] = q[tid]
    return results, q


def factor_evidence(folder):
    data = pd.read_csv(folder / "ic.csv")
    out = {}
    for (board, rule), g in data.groupby(["board", "rule"]):
        row = {"coverage": float(g.labeled.sum() / g.candidates.sum())}
        for field in ("raw_ic", "neutral_ic"):
            nw = newey_west_tstat(g[field], lag=1)
            row[field] = {"mean": nw.mean, "t": nw.t_stat, "p": nw.p_value_two_sided, "n": nw.n_obs}
        out[f"{board}/{rule}"] = row
    for field in ("raw_ic", "neutral_ic"):
        q = benjamini_hochberg_fdr({k: v[field]["p"] for k, v in out.items()})
        for k, v in out.items():
            v[field]["q"] = q[k]
    return out


def compare(metrics, windows, tests):
    starts = [p for p in windows if p.startswith("start_")]
    result = {}
    for rule in NEW:
        criteria = {}
        capital_checks = {}
        for cap in CAPITALS:

            def stat(phase, choice, stress="base"):
                return metrics[account(phase, choice, cap, stress)]

            improved = all(
                stat(p, rule)["total"] > stat(p, "split")["total"]
                and stat(p, rule)["dd"] <= stat(p, "split")["dd"]
                for p in ("long", "recent")
            )
            stress_win = bool(
                stat("recent", rule, "stress")["total"] > stat("recent", "split", "stress")["total"]
            )
            differences = [stat(p, rule)["total"] - stat(p, "split")["total"] for p in starts]
            n_plus = sum(bool(x > 0) for x in differences)
            sig = tests[f"{rule}/{cap}"]
            capital_checks[str(cap)] = {
                "improved": improved,
                "stress_wins": stress_win,
                "rolling_wins": n_plus,
                "rolling_n": len(starts),
                "rolling_median": float(np.median(differences)),
                "rolling_worst": min(differences),
                "rolling_delta": dict(zip(starts, differences)),
                "positive_significant": sig["mean"] > 0 and sig["q"] <= 0.1,
                "target_20": bool(stat("long", rule)["cagr"] >= 0.2),
            }
            criteria[str(cap)] = improved and stress_win and n_plus > len(starts) / 2
        pre = (
            metrics[account("long", rule, 100000)]["pre_minutes"]
            > metrics[account("long", "split", 100000)]["pre_minutes"]
        )
        robust = all(criteria.values()) and pre
        significant = all(c["positive_significant"] for c in capital_checks.values())
        result[rule] = {
            "capital": capital_checks,
            "pre_beats": pre,
            "robust": robust,
            "significant": significant,
            "confirmed": robust and significant,
        }
    return result


def review(folder):
    receipt = read_json(folder / "receipt.json")
    if any(sha256(folder / f) != h for f, h in receipt["outputs"].items()):
        raise ValueError("账户版本校验失败")
    nav = pd.read_csv(folder / "nav.csv.gz")
    verified_days = audit_baseline(nav)
    groups, metrics = account_metrics(folder, nav, receipt["windows"])
    caps = capacity_checks(folder)
    if any(v["large"] or v["over_day"] for v in caps.values()):
        raise ValueError("超出预定成交上限")
    tests, q = cumulative_tests(groups, receipt["version"])
    checks = compare(metrics, receipt["windows"], tests)
    basket = read_json(MAIN_STUDY / "outcome.json")["accounts"]
    extra = {
        k: v for k, v in basket.items() if k.startswith("both/") and "/basket/" in k and k.endswith("/0")
    }
    outcome = {
        "version": receipt["version"],
        "windows": receipt["windows"],
        "accounts": metrics,
        "basket": extra,
        "checks": checks,
        "tests": tests,
        "factor_ic": factor_evidence(folder),
        "capacity": caps,
        "cumulative_q": q,
        "family_n": len(q),
        "baseline_days_checked": verified_days,
    }
    dest = folder / "outcome.json"
    if dest.is_file():
        if read_json(dest) != outcome:
            raise ValueError("复核结果与同版回执不一致")
    else:
        json_new(dest, outcome)
    audit = {
        "version": receipt["version"],
        "receipt_sha256": sha256(folder / "receipt.json"),
        "source": {p.name: sha256(p) for p in (Path(__file__), HERE / "review.py", OLD / "evaluate.py")},
        "results": {f: sha256(folder / f) for f in ("outcome.json", "annual.csv", "stock_pnl.csv.gz")},
    }
    audit_file = folder / "audit_receipt.json"
    if not audit_file.is_file():
        json_new(audit_file, audit)
    elif read_json(audit_file) != audit:
        raise ValueError("统计代码或审计产物指纹改变")
    for rule, label in RULES.items():
        s = metrics[account("recent", rule, 30000)]
        l = metrics[account("long", rule, 30000)]
        print(f"{label}: 3万近期 {s['total']:.2%}, 长期年化 {l['cagr']:.2%}, 回撤 {l['dd']:.2%}")
    print(folder, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--write", action="store_true", required=True)
    review(parser.parse_args().folder)
