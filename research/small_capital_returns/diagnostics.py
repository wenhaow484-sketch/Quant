"""Ex-post characterization of ranking signals and coverage-matched published price indices."""
from __future__ import annotations

import argparse
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from common import CACHE, FIRST, LAST, RECENT, ROOT, STUDY, PublicationReader, data_api, fingerprint, json_new, load_settings, read_frame, read_json, sha256
from portfolio import NAMES, WEEKLY, score_and_controls
from reversal import REVERSAL, REV_WEEKLY, reversal_score
from quant_core.research_stats import benjamini_hochberg_fdr, neutralize_cross_section, newey_west_tstat


def signal_diagnostics(dm):
    manifest = read_json(dm)
    dates = sorted(d for part in manifest["months"].values() for d in part["meta"]["days"])
    periods = {d: (date.fromisoformat(d).isocalendar()[:2], d[:7]) for d in dates}
    sessions = {d: i for i, d in enumerate(dates)}
    pending, rows = {}, []
    for month, ref in sorted(manifest["months"].items()):
        if month < FIRST[:7]:
            continue
        raw = read_frame(dm.parent, ref, columns=["trade_date", "security_id", "eligible", "r20", "r120", "vol60",
                                                  "size", "ep", "bp", "avg_amount_20d_cny"])
        for d, f in raw.groupby("trade_date", sort=True):
            seq = sessions[d]
            if seq in pending:
                label = f.set_index("security_id").r20
                for rule, known, n_candidates, earlier in pending.pop(seq):
                    joined = known.join(label.rename("fwd")).dropna(subset=["score", "fwd"])
                    raw_ic = joined.score.rank().corr(joined.fwd.rank()) if len(joined) >= 20 else None
                    clean = joined.dropna(subset="resid")
                    neutral_ic = clean.resid.rank().corr(clean.fwd.rank()) if len(clean) >= 20 else None
                    rows.append((earlier, d, rule, n_candidates, len(joined), len(clean), raw_ic, neutral_ic))
            if seq + 20 >= len(dates) or dates[seq + 1] < FIRST:
                continue
            weekly, monthly = (p != q for p, q in zip(periods[d], periods[dates[seq + 1]]))
            if not (monthly or weekly or dates[seq + 1] == FIRST):
                continue
            size = f.set_index("security_id")["size"]
            for rule in (*NAMES, *REVERSAL):
                if not ((weekly if rule in WEEKLY | REV_WEEKLY else monthly) or dates[seq + 1] == FIRST):
                    continue
                score = reversal_score(f, rule) if rule in REVERSAL else score_and_controls(f, rule)[0]
                if score.empty:
                    continue
                known = score.rename("score").to_frame()
                if rule == "small_profit":
                    # This signal is precisely minus size. After removing size its residual is identically zero.
                    known["resid"] = np.nan
                else:
                    exposure = size.reindex(known.index).rename("log_cap").to_frame()
                    known["resid"] = neutralize_cross_section(known.score.rank(pct=True), exposure.rank(pct=True))
                pending.setdefault(seq + 20, []).append((rule, known, len(score), d))
    series = pd.DataFrame(rows, columns=["signal_date", "label_end", "rule", "candidate_count", "labeled_count",
                                          "neutral_count", "raw_ic", "neutral_ic"])
    stats = {}
    for r, g in series.groupby("rule"):
        info = dict(dates=len(g), label_coverage=float(g.labeled_count.sum()/g.candidate_count.sum()))
        for col in ("raw_ic", "neutral_ic"):
            nw = newey_west_tstat(g[col], lag=4 if r in WEEKLY | REV_WEEKLY else 1)
            info[col] = (dict(mean=nw.mean, t=nw.t_stat, p=nw.p_value_two_sided, dates=nw.n_obs)
                         if np.isfinite(nw.t_stat) else None)
        stats[r] = info
    for col in ("raw_ic", "neutral_ic"):
        # The structurally absent pure-size residual contributes p=1 to the eight-way family.
        q = benjamini_hochberg_fdr({r: stat[col]["p"] if stat[col] else 1. for r, stat in stats.items()})
        for r, stat in stats.items():
            if stat[col]:
                stat[col]["q8"] = q[r]
    return series, stats


def benchmark(folders):
    ref = read_json(ROOT / "docs" / "research_reference_summary.json")["dataset"]
    reader = PublicationReader(load_settings())
    b = reader.json(ref)
    indices = pd.concat([data_api.read_pinned_parquet(reader.file(v)) for k, v in b["outputs"].items()
                         if k.startswith("indices_")], ignore_index=True)
    indices.trade_date = pd.to_datetime(indices.trade_date).dt.strftime("%Y-%m-%d")
    if indices.duplicated(["index_code", "trade_date"]).any() or not indices.return_type.eq("price_index_no_dividend_reinvestment").all():
        raise ValueError("基准单位或日期有误")
    charts = pd.concat([pd.read_csv(f / "nav.csv.gz", usecols=["account", "date", "equity"]) for f in folders])
    stats = {}
    for phase, mode, start in (("long", "day", FIRST), ("recent", "minute", RECENT)):
        dates = sorted(charts.loc[charts.account.str.startswith(phase + "/"), "date"].unique())
        use = [d for d in dates if start <= d <= min(LAST, indices.trade_date.max())]
        metrics = {}
        for code, g in indices.loc[indices.trade_date.between(use[0], use[-1])].groupby("index_code"):
            g = g.sort_values("trade_date")
            if use != g.trade_date.tolist() or g.pre_close.iloc[0] <= 0:
                raise ValueError("指数与账户交易日不符")
            metrics[code] = float(g.close.iloc[-1] / g.pre_close.iloc[0] - 1)
        performance = {k.split('/')[2]: float(g.loc[g.date.eq(use[-1]), 'equity'].iloc[0] / 100000 - 1)
                       for k, g in charts.loc[charts.account.str.startswith(f"{phase}/{mode}/")
                                              & charts.account.str.endswith('/100000/base/0')].groupby('account')}
        stats[phase] = dict(first=use[0], last=use[-1], dates=len(use), indices=metrics, accounts=performance)
    return {"source":ref, "periods":stats}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("folders", nargs="+", type=Path)
    p.add_argument("--write", action="store_true", required=True)
    args = p.parse_args()
    receipts = [read_json(f/"receipt.json") for f in args.folders]
    daily = receipts[0]["inputs"]["daily"]
    if any(r["inputs"]["daily"] != daily for r in receipts):
        raise ValueError("输入版本不一致")
    dm = CACHE / daily["dir"] / "manifest.json"
    if sha256(dm) != daily["sha256"]:
        raise ValueError("已发布行情清单哈希不符")
    folder = STUDY / ("diagnostics-" + fingerprint([sha256(Path(__file__)), [r["version"] for r in receipts]])[:16])
    series, stats = signal_diagnostics(dm)
    result = {"stock_signals": stats, "benchmark": benchmark(args.folders)}
    folder.mkdir(exist_ok=True)
    series.to_csv(folder / "signal_ic.csv", index=False, encoding="utf-8-sig")
    if not (folder / "diagnostics.json").exists():
        json_new(folder / "diagnostics.json", result)
    elif read_json(folder / "diagnostics.json") != result:
        raise ValueError("诊断复算不一致")
    print(folder)


if __name__ == "__main__":
    main()
