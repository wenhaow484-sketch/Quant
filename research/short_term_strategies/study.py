"""Run the fixed short-horizon portfolios on immutable, locally published evidence."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from inputs import CACHE, EXEC_TIMES, PROJECT_ROOT, fingerprint, prepare
from account import Account, INITIAL
from signals import ARMS, RULES, daily_plans, features, validate_formulas
from quant_core import data_api
from quant_core.lake import sha256
from quant_core.research_stats import TrialLedger, benjamini_hochberg_fdr, newey_west_tstat


DEV = "2021-05-06"
MINUTE_START = "2024-10-08"
TEST = "2025-09-01"
ROOT = PROJECT_ROOT / "outputs" / "short_term_strategies"
SOURCE = Path(__file__).resolve().parent
SPOTS = ["px0931", "px0935", "px1400", "px1445"]
EXEC_COLS = [prefix+time for time in EXEC_TIMES for prefix in ("vwap", "high", "shares")]
BAR_COLS = ["pre_close", "limit_up", "limit_down", "close", "mark_ok", "is_st",
            "auction_price", "auction_volume_shares", *EXEC_COLS]


def run_accounts(manifest):
    validate_formulas()
    cal = manifest["calendar"]
    ordinal = {d: i for i,d in enumerate(cal)}
    last = {"dev": ordinal[max(d for d in cal if d < TEST)], "test": len(cal)-1}
    books = {}
    first_quote, tail, previous = {}, None, None
    quality = {"days": len(cal), "conflicting_auction_opens": 0, "minute_sessions": 0}
    for month, info in sorted(manifest["months"].items()):
        path = CACHE / info["file"]
        if sha256(path) != info["sha256"]:
            raise ValueError("研究输入缓存指纹变化")
        raw = data_api.read_pinned_parquet(path)
        raw["session"] = raw.trade_date.map(ordinal).astype(int)
        quality["minute_sessions"] += raw.trade_date.nunique() if "px0935" in raw.columns else 0
        for col in [*SPOTS, *EXEC_COLS]:
            if col not in raw:
                raw[col] = np.nan
        bad = raw.auction_price.gt(0) & raw.open.sub(raw.auction_price).abs().gt(.005)
        quality["conflicting_auction_opens"] += int(bad.sum())
        if bad.any():
            raise ValueError("已获核准的竞价价与日开盘冲突，需复核")
        raw["mark_ok"] = (raw.identity_warning.eq(False) & raw.is_suspended.eq(False)
                          & raw.trade_status_native.astype(str).eq("0") & raw.units_verified.eq(True)).fillna(False)
        valid = raw.mark_ok & raw.close.gt(0)
        for sid, seq in raw.loc[valid].groupby("security_id", sort=False).session.min().items():
            first_quote.setdefault(sid, int(seq))
        start = int(raw.session.min())
        window = pd.concat([tail, raw], ignore_index=True) if tail is not None else raw
        f = features(window, start, first_quote)
        tail = window.loc[window.session.ge(int(raw.session.max())-22)].copy()
        for day, current in f.groupby("trade_date", sort=True):
            seq = ordinal[day]
            today = current.set_index("security_id")
            if previous is not None and day >= DEV:
                phase = "dev" if day < TEST else "test"
                drain = seq > last[phase]-5
                minute_active = day >= MINUTE_START
                plans = {} if drain else daily_plans(previous, today, seq, minute_active)
                live = []
                needed = set()
                for rule in RULES:
                    if rule.clock != "auction" and not minute_active:
                        continue
                    for arm in ARMS:
                        orders = plans.get(rule.key, {}).get(arm, ())
                        needed.update(o.sid for o in orders)
                        for stress in (False, True):
                            key = phase, rule.key, arm, stress
                            if key not in books:
                                books[key] = Account(rule, stress=stress, audit=arm=="strategy" and not stress)
                            book = books[key]
                            needed.update(book.positions)
                            live.append((book, orders))
                relevant = today.loc[today.index.isin(needed), BAR_COLS].copy()
                relevant["is_st"] = ~relevant.is_st.eq(False).fillna(False)
                bars = {r.Index: r for r in relevant.itertuples()}
                for book, orders in live:
                    book.step(day, seq, bars, orders, terminal=seq==last[phase])
            previous = today
        if month.endswith(("-06", "-12")):
            print(f"账户已核算至 {month}", flush=True)
    return books, quality


def metrics(nav):
    v = nav.equity.to_numpy(dtype=float)
    base = np.r_[INITIAL, v]
    ret = pd.Series(v/base[:-1]-1, index=nav.index)
    return {
        "net": float(v[-1]/INITIAL-1), "max_drawdown": float((base/np.maximum.accumulate(base)-1).min()),
        "annualized": float((v[-1]/INITIAL)**(252/len(v))-1), "days": len(v),
        "buy_days": int(nav.bought.gt(0).sum()), "buy_fills": int(nav.bought.sum()),
        "buy_intents": int(nav.planned.sum()), "sell_fills": int(nav.sold.sum()),
        "blocked_or_partial_sell_orders": int(nav.remaining_on_exit.sum()),
        "terminal_inventory": float(nav.terminal_inventory.iloc[-1]), "costs": float(nav.costs.sum()),
        "mean_invested": float((1-nav.cash/nav.marked_equity).mean()),
    }, ret


def evaluate(books):
    curves, order_frames, results = [], [], {}
    for phase in ("dev", "test"):
        result = results[phase] = {}
        for rule in RULES:
            result[rule.key] = {}
            for stress in (False, True):
                key = "stress" if stress else "base"
                by_arm = {}
                for arm in ARMS:
                    book = books[phase, rule.key, arm, stress]
                    nav = pd.DataFrame(book.nav).set_index("date")
                    by_arm[arm] = nav
                    curves.append(nav.reset_index().assign(phase=phase, rule=rule.key, arm=arm, scenario=key))
                    if book.orders:
                        order_frames.append(pd.DataFrame(book.orders).assign(phase=phase, rule=rule.key))
                st = by_arm["strategy"]
                peers = pd.concat([by_arm[a].equity.rename(a) for a in ARMS[1:]], axis=1)
                if peers.isna().any().any() or not st.index.equals(peers.index):
                    raise ValueError("策略和对照日期不匹配")
                basket = peers.mean(axis=1)
                stat, returns = metrics(st)
                peer_ret = basket / basket.shift(1, fill_value=INITIAL) - 1
                nw = newey_west_tstat(returns-peer_ret, lag=5)
                peer_net = float(basket.iloc[-1]/INITIAL-1)
                stat.update(peer_net=peer_net, excess=stat["net"]-peer_net,
                            peer_nets=[float(v/INITIAL-1) for v in peers.iloc[-1]],
                            daily_excess_bp=float((returns-peer_ret).mean()*10000),
                            nw_t=nw.t_stat if math.isfinite(nw.t_stat) else None,
                            p=nw.p_value_two_sided if math.isfinite(nw.p_value_two_sided) else 1.,
                            corp_actions=books[phase,rule.key,"strategy",stress].corporate_actions)
                result[rule.key][key] = stat
    return results, pd.concat(curves, ignore_index=True), pd.concat(order_frames, ignore_index=True)


def strong(stat):
    return stat["net"]>0 and stat["excess"]>0 and stat["daily_excess_bp"]>0


def decisions(results, ledger, version):
    pvalues = {rule.key: results["test"][rule.key]["base"]["p"] for rule in RULES}
    qvalues = benjamini_hochberg_fdr(pvalues)
    window = "short_term_portfolio_daily_excess_2025-09-01_2026-12-02"
    family_n = len(RULES)
    if ledger is not None:
        known = {e["trial_id"] for e in ledger.load_all(window=window)}
        trial_ids = {}
        for rule in RULES:
            stat = results["test"][rule.key]["base"]
            trial = f"{rule.key}:{version}:{window}"
            trial_ids[rule.key] = trial
            if trial not in known:
                ledger.record(hypothesis_id=rule.key, window=window, horizon=rule.horizon, trial_id=trial,
                              nw_tstat=stat["nw_t"] or 0., p_value=stat["p"], admitted=False,
                              notes="原始检验。最终判据和校正值见版本结果。")
        cumulative, family_n = ledger.cumulative_fdr_by_trial(window=window)
        qvalues = {k: cumulative[v] for k,v in trial_ids.items()}
    passed = []
    for rule in RULES:
        left = results["dev"][rule.key]["base"]
        right = results["test"][rule.key]["base"]
        stress = results["test"][rule.key]["stress"]
        checks = dict(development=strong(left), held_out=strong(right), sufficient_days=min(left["buy_days"],
                      right["buy_days"])>=60, corrected=qvalues[rule.key]<=.10, stressed=strong(stress))
        right.update(q=qvalues[rule.key], checks=checks)
        if all(checks.values()):
            passed.append(rule.key)
    return passed, family_n


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", type=Path, help="已冻结的本地输入清单")
    parser.add_argument("--write", action="store_true", help="保存本地研究结果或建立缓存")
    args = parser.parse_args()
    if args.inputs is None and not args.write:
        parser.error("首次生成缓存需 --write；只读复算可指定 --inputs")
    src = args.inputs or prepare()
    manifest = json.loads(src.read_text(encoding="utf-8"))
    if not manifest.get("calendar") or fingerprint(manifest) != src.stem:
        raise ValueError("输入清单指纹错误")
    files = {n: sha256(SOURCE/n) for n in ("inputs.py", "signals.py", "account.py", "study.py")}
    if files["inputs.py"] != manifest["code"]:
        raise ValueError("研究输入代码已变动，请重建缓存")
    version = fingerprint([src.stem, files])
    books, quality = run_accounts(manifest)
    results, nav, orders = evaluate(books)
    ledger = TrialLedger(ROOT/"trials.jsonl") if args.write else None
    passed, n = decisions(results, ledger, version)
    report = dict(version=version, inputs=src.name, files=files, quality=quality, trials=n, passed=passed,
                  results=results)
    if args.write:
        ROOT.mkdir(parents=True, exist_ok=True)
        dest = ROOT / version[:16]
        if dest.exists():
            old = json.loads((dest/"summary.json").read_text(encoding="utf-8"))
            if old != report:
                raise ValueError("相同版本的结果不一致")
        else:
            with TemporaryDirectory(dir=ROOT) as tmp:
                stage = Path(tmp)/"study"
                stage.mkdir()
                (stage/"summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2,
                                                 allow_nan=False), encoding="utf-8")
                nav.to_csv(stage/"accounts.csv.gz", index=False, compression="gzip")
                orders.to_csv(stage/"orders.csv.gz", index=False, compression="gzip")
                (stage/"inputs.json").write_bytes(src.read_bytes())
                stage.rename(dest)
        print(dest)
    for rule in RULES:
        d, h, s = (results[p][rule.key][c] for p,c in (("dev","base"),("test","base"),("test","stress")))
        print(rule.key, "dev", round(d["net"],4), round(d["excess"],4), "test",round(h["net"],4),
              round(h["peer_net"],4),"dd",round(h["max_drawdown"],4),"q",round(h["q"],4),
              "stress",round(s["net"],4),"fills",h["buy_fills"],"pass",rule.key in passed)


if __name__ == "__main__":
    main()
