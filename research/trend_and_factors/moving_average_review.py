"""Reconcile the funded moving-average accounts and all prespecified paired tests."""

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from sources import HERE, OLD, OUT, STUDY, json_new, read_json, sha256
from iteration_review import CAPITALS, account, account_metrics, daily_returns, factor_evidence
from moving_averages import NAMES, PARENT, PREVIOUS, REFERENCES
from review import WINDOW, capacity_checks
from quant_core.research_stats import TrialLedger, benjamini_hochberg_fdr, newey_west_tstat


def reproduce_controls(nav):
    def select(frame):
        part = frame.loc[frame.account.str.split("/").str[3].isin(REFERENCES)]
        return part.set_index(["account", "date"]).sort_index()

    current = select(nav)
    prior = select(pd.read_csv(PREVIOUS / "nav.csv.gz"))
    if not current.index.equals(prior.index) or not np.allclose(current, prior, rtol=0, atol=0.00002):
        raise ValueError("三个旧对照的资金、持股或成交未按日复现")
    return len(prior)


def paired_tests(groups, version, prior):
    ledger = TrialLedger(OUT / "trials.jsonl")
    existing = {r["trial_id"] for r in ledger.load_all(window=WINDOW)}
    tested, keys = {}, {}
    for rule, parent in PARENT.items():
        for cap in CAPITALS:
            before = groups[account("recent", parent, cap)]
            after = groups[account("recent", rule, cap)]
            if before.date.tolist() != after.date.tolist():
                raise ValueError("配对账户缺日")
            diff = daily_returns(after, cap) - daily_returns(before, cap)
            nw = newey_west_tstat(diff, lag=20)
            trial = f"moving_average/{rule}-vs-{parent}/{cap}/{version}/{WINDOW}"
            if trial not in existing:
                ledger.record(
                    hypothesis_id=f"moving_average/{rule}-vs-{parent}/{cap}",
                    window=WINDOW,
                    horizon=20,
                    nw_tstat=nw.t_stat,
                    p_value=nw.p_value_two_sided,
                    admitted=False,
                    trial_id=trial,
                    notes="事前指定的直接对照；六项均线改法，两种本金。",
                )
            name = f"{rule}/{cap}"
            keys[name] = trial
            tested[name] = dict(
                parent=parent,
                mean=nw.mean,
                t=nw.t_stat,
                p=nw.p_value_two_sided,
                low=nw.mean - 1.96 * nw.se,
                high=nw.mean + 1.96 * nw.se,
            )
    all_local = ledger.load_all(window=WINDOW)
    stop = max(i for i, row in enumerate(all_local) if row["trial_id"] in keys.values())
    family = TrialLedger(STUDY / "trials.jsonl").load_all(window=WINDOW) + all_local[: stop + 1]
    pvals = {row["trial_id"]: row["p_value"] for row in family}
    if not set(prior["cumulative_q"]) <= pvals.keys() or len(pvals) < prior["family_n"] + len(keys):
        raise ValueError("累计多重检验账本不完整")
    q = benjamini_hochberg_fdr(pvals)
    for name, trial in keys.items():
        tested[name]["q"] = q[trial]
    return tested, q


def stock_ic(folder, prior, version):
    results = factor_evidence(folder)
    ledger = TrialLedger(OUT / "trials.jsonl")
    for field in ("raw_ic", "neutral_ic"):
        window = f"low_amount_1_10_monthly_ic20_{field}_2021-02_2026-12"
        existing = {r["trial_id"] for r in ledger.load_all(window=window)}
        new_keys = {}
        for source, rows in ((prior["version"], prior["factor_ic"]), (version, results)):
            for key, values in rows.items():
                stat = values[field]
                trial = f"{window}/{key}/{source}"
                if trial not in existing:
                    ledger.record(
                        hypothesis_id=key,
                        window=window,
                        horizon=20,
                        nw_tstat=stat["t"],
                        p_value=stat["p"],
                        admitted=False,
                        trial_id=trial,
                        notes="同板同候选池的历史月末检验。",
                    )
                if source == version:
                    new_keys[key] = trial
        entries = ledger.load_all(window=window)
        stop = max(i for i, r in enumerate(entries) if r["trial_id"] in new_keys.values())
        family = {r["trial_id"]: r["p_value"] for r in entries[: stop + 1]}
        q = benjamini_hochberg_fdr(family)
        for key, trial in new_keys.items():
            results[key][field].update(q=q[trial], family_n=len(q))
    return results


def checks(metrics, windows, tests):
    starts = [p for p in windows if p.startswith("start_")]
    result = {}
    for rule, parent in PARENT.items():
        capital_checks = {}
        for cap in CAPITALS:

            def pair(phase, stress="base"):
                return [metrics[account(phase, name, cap, stress)] for name in (rule, parent)]

            periods = [pair("long"), pair("recent")]
            improved = all(a["total"] > b["total"] and a["dd"] <= b["dd"] for a, b in periods)
            rolling = {k: float(a["total"] - b["total"]) for k in starts for a, b in [pair(k)]}
            stress, ref_stress = pair("recent", "stress")
            tests_row = tests[f"{rule}/{cap}"]
            capital_checks[str(cap)] = {
                "improved": improved,
                "stress_wins": bool(stress["total"] > ref_stress["total"]),
                "rolling_wins": sum(x > 0 for x in rolling.values()),
                "rolling_delta": rolling,
                "pre_beats": periods[0][0]["pre_minutes"] > periods[0][1]["pre_minutes"],
                "positive_significant": tests_row["mean"] > 0 and tests_row["q"] <= 0.10,
            }
        robust = capital_checks["100000"]["pre_beats"] and all(
            r["improved"] and r["stress_wins"] and r["rolling_wins"] > len(starts) / 2
            for r in capital_checks.values()
        )
        result[rule] = dict(
            parent=parent,
            capital=capital_checks,
            robust=robust,
            confirmed=robust and all(r["positive_significant"] for r in capital_checks.values()),
        )
    return result


def immutable(path, value):
    if path.is_file():
        if read_json(path) != value:
            raise ValueError("已有回执与复核不符 " + path.name)
    else:
        json_new(path, value)


def review(folder):
    receipt = read_json(folder / "receipt.json")
    prior = read_json(PREVIOUS / "outcome.json")
    if sha256(PREVIOUS / "outcome.json") != receipt["inputs"]["previous"]:
        raise ValueError("旧对照版本不匹配")
    for name, h in receipt["outputs"].items():
        if sha256(folder / name) != h:
            raise ValueError("回放校验失败 " + name)
    nav = pd.read_csv(folder / "nav.csv.gz")
    control_days = reproduce_controls(nav)
    groups, metrics = account_metrics(folder, nav, receipt["windows"])
    caps = capacity_checks(folder)
    for name in metrics.keys() - caps.keys():
        if metrics[name]["buys"] or metrics[name]["sells"]:
            raise ValueError("有成交的账户缺容量记录 " + name)
        caps[name] = dict(fills=0, large=0, over_day=0, max_share=0.0)
    if set(caps) != set(metrics) or any(v["large"] or v["over_day"] for v in caps.values()):
        raise ValueError("成交容量账户缺失或越界")
    tests, q = paired_tests(groups, receipt["version"], prior)
    comparisons = checks(metrics, receipt["windows"], tests)
    result = dict(
        version=receipt["version"],
        windows=receipt["windows"],
        accounts=metrics,
        capacity=caps,
        checks=comparisons,
        tests=tests,
        family_n=len(q),
        cumulative_q=q,
        factor_ic=stock_ic(folder, prior, receipt["version"]),
        baseline_days_checked=control_days,
    )
    immutable(folder / "outcome.json", result)
    audit = dict(
        version=receipt["version"],
        receipt_sha256=sha256(folder / "receipt.json"),
        code={
            p.name: sha256(p)
            for p in (Path(__file__), HERE / "review.py", HERE / "iteration_review.py", OLD / "evaluate.py")
        },
        results={n: sha256(folder / n) for n in ("outcome.json", "annual.csv", "stock_pnl.csv.gz")},
    )
    immutable(folder / "audit_receipt.json", audit)
    for rule, label in NAMES.items():
        long, recent = [metrics[account(p, rule, 30000)] for p in ("long", "recent")]
        print(
            f"{label}: 长期年化 {long['cagr']:.2%} 回撤 {long['dd']:.2%}，近期 {recent['total']:+.2%} 回撤 {recent['dd']:.2%}"
        )
    print(folder, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--write", action="store_true", required=True)
    review(parser.parse_args().folder)
