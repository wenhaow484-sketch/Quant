"""Replay fixed improvements to the funded main-board / ChiNext portfolio."""

import argparse
from collections import deque
import csv
from datetime import date
import gzip
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from sources import HERE, OLD, OUT, ROOT, fingerprint, json_new, read_frame, read_json, sha256
from basket import Band
from portfolio import NAV, ORDERS, venue
from rotation import five_ranks
from run import IC, WINDOWS, pins
from signals import Equities, Watch
from quant_core.research_stats import validate_economic_formula


SORTS = {"split": "原各半", "value": "盈利估值", "shrink": "相对缩量", "mix": "盈利估值与缩量"}
GATE = "_pause"
RULES = {**SORTS, **{name + GATE: label + "＋弱市暂停买入" for name, label in SORTS.items()}}
BOARDS = ("main", "gem")
PRIOR = OUT / "bd76333806e674c3"
MAIN_STUDY = OUT / "c77868e73210d93f"


def contraction(history, ids):
    """Ratio for t-19..t versus t-119..t-20; any incomplete block is missing."""
    if len(history) < 101:
        return pd.Series(np.nan, index=ids, dtype=float)
    earlier = pd.concat([history[-1 - n].reindex(ids) for n in (20, 40, 60, 80, 100)], axis=1)
    normal = earlier.mean(axis=1, skipna=False)
    return history[-1].reindex(ids) / normal.where(normal.gt(0))


def score_candidates(candidates, rule):
    scored = candidates.copy()
    ranks = []
    if rule in ("value", "mix"):
        scored = scored.loc[scored.ep.gt(0) & scored.bp.gt(0)]
    if rule in ("shrink", "mix"):
        scored = scored.dropna(subset=["contraction"])
    if rule in ("value", "mix"):
        ranks.append(scored.groupby("bucket").ep.rank(pct=True))
    if rule in ("shrink", "mix"):
        ranks.append(scored.groupby("bucket").contraction.rank(ascending=False, pct=True))
    scored["score"] = sum(ranks) / len(ranks)
    return scored


def monthly_watches(board, history):
    original = five_ranks(board)[0]
    ranked = board.loc[board.eligible].sort_values(["avg_amount_20d_cny", "security_id"]).copy()
    fraction = np.arange(1, len(ranked) + 1) / max(1, len(ranked))
    eligible = (fraction > 0.01) & (fraction <= 0.10)
    f = ranked.loc[eligible].set_index("security_id", drop=False).copy()
    f["bucket"] = np.clip(np.floor((fraction[eligible] - 0.01) / 0.018).astype(int), 0, 4)
    f["distance"] = np.abs(fraction[eligible] - (0.01 + (f.bucket + 0.5) * 0.018))
    f["contraction"] = contraction(history, f.index)
    watches = {"split": original}
    scores = {}
    for rule in ("value", "shrink", "mix"):
        scored = score_candidates(f, rule)
        scores[rule] = scored.score.copy()
        ordered = scored.reset_index(drop=True).sort_values(
            ["bucket", "score", "distance", "security_id"], ascending=[True, False, True, True]
        )
        ordered["within_bucket"] = ordered.groupby("bucket").cumcount()
        entries = tuple(ordered.sort_values(["within_bucket", "bucket"]).security_id)
        watches[rule] = Watch.make(Band(entries, original.band.keep))
    return watches, scores


def next_gate(values, current):
    values = values.dropna()
    if len(values) < 20:
        return False
    fraction = values.gt(0).mean()
    if fraction <= 0.45:
        return False
    if fraction >= 0.55:
        return True
    return current


def study_windows(days):
    windows = {name: [d for d in days if lo <= d <= hi] for name, (lo, hi) in WINDOWS.items()}
    minute = windows["recent"]
    quarter = None
    for i, d in enumerate(minute):
        when = date.fromisoformat(d)
        now = (when.year, (when.month - 1) // 3 + 1)
        if now != quarter and i + 252 <= len(minute):
            windows[f"start_{d}"] = minute[i : i + 252]
        quarter = now
    return windows


def make_books(phase):
    mode = "day" if phase in ("early", "long") else "minute"
    variants = [(100000, False), (30000, False)]
    if phase in ("long", "recent"):
        variants.extend([(100000, True), (30000, True)])
    books = []
    for rule in RULES:
        sort = rule.removesuffix(GATE)
        if phase == "early" and sort in ("value", "mix"):
            continue
        for capital, stress in variants:
            accounts = []
            for _ in BOARDS:
                account = Equities("both", phase, rule, mode, capital // 2, stress=stress)
                account.slots = 5
                account.label = f"both/{phase}/{mode}/{rule}/{capital}/{account.tag}/0"
                accounts.append(account)
            books.append((rule, accounts))
    return books


def write_month(books, nw, ow):
    for phase in books.values():
        for _, pair in phase:
            left, right = pair
            for x, y in zip(left.nav, right.nav, strict=True):
                if x[:2] != y[:2]:
                    raise ValueError("两个子账户的日期或编号不符")
                nw.writerow((*x[:2], *(a + b for a, b in zip(x[2:], y[2:], strict=True))))
            for account in pair:
                ow.writerows(account.orders)
                account.orders.clear()
                account.nav.clear()


def covered_stocks(phases, watches, booked):
    # Other priority rules use subsets of the original entry band. Old holdings can lie outside it.
    needed = set()
    for phase in phases:
        for board in BOARDS:
            needed.update(watches[phase][board]["split"].band.entries)
        for _, pair in booked[phase]:
            for account in pair:
                needed.update(account.hold)
    return needed


def replay(stage, paths):
    meta = {k: [read_json(p) for p in pair] for k, pair in paths.items()}
    days = sorted(d for month in meta["daily"][0]["months"].values() for d in month["meta"]["days"])
    if len(set(days)) != len(days):
        raise ValueError("交易日日历重复")
    for lane, (old, new) in meta.items():
        if old["months"].keys() != new["months"].keys():
            raise ValueError("两板覆盖不符 " + lane)
    windows = study_windows(days)
    active = {day: [] for day in days}
    booked = {k: make_books(k) for k in windows}
    for phase, dates in windows.items():
        for day in dates:
            active[day].append(phase)
    following = dict(zip(days, days[1:]))
    closeout = {phase: set(dates[-10:]) for phase, dates in windows.items()}
    uses_minute = set(windows["recent"])
    updated = {}
    watches = {}
    gate = {board: False for board in BOARDS}
    amount_history = deque(maxlen=101)
    diagnostics = IC()
    prev = {}
    with (
        gzip.open(stage / "nav.csv.gz", "wt", newline="", encoding="utf-8", compresslevel=2) as nav_out,
        gzip.open(stage / "orders.csv.gz", "wt", newline="", encoding="utf-8", compresslevel=2) as ord_out,
    ):
        nw, ow = csv.writer(nav_out), csv.writer(ord_out)
        nw.writerow(NAV)
        ow.writerow(ORDERS)
        for month in meta["daily"][0]["months"]:

            def month_frames(lane):
                return [read_frame(p.parent, m["months"][month]) for p, m in zip(paths[lane], meta[lane])]

            main, gem = month_frames("daily")
            frame = pd.concat([main.assign(growth=False), gem.assign(growth=True)], ignore_index=True)
            minutes = {}
            if month in meta["minutes"][0]["months"]:
                minutes = dict(tuple(pd.concat(month_frames("minutes")).groupby("trade_date", sort=False)))
            for day, f in frame.groupby("trade_date", sort=True):
                seq = int(f.session.iloc[0])
                if day in uses_minute and day not in minutes:
                    raise ValueError("一分钟行情缺日 " + day)
                if active[day]:
                    need = covered_stocks(active[day], watches, booked)
                    bars = venue(
                        f.loc[f.security_id.isin(need)],
                        minutes[day].drop(columns="trade_date") if day in minutes else None,
                    )
                    for phase in active[day]:
                        for rule, pair in booked[phase]:
                            sort = rule.removesuffix(GATE)
                            for board, account in zip(BOARDS, pair):
                                watch = watches[phase][board][sort]
                                if rule.endswith(GATE) and not gate[board]:
                                    watch = watches[phase][board]["paused"]
                                account.step(
                                    day,
                                    seq,
                                    prev,
                                    bars,
                                    watch,
                                    updated[phase],
                                    day in closeout[phase],
                                    day == windows[phase][-1],
                                )
                if seq in diagnostics.wait:
                    diagnostics.measure(f, seq, day)
                nxt = following.get(day)
                if nxt is None:
                    continue
                amount_history.append(pd.Series(f.avg_amount_20d_cny.to_numpy(), index=f.security_id))
                weekly = (
                    date.fromisoformat(nxt).isocalendar()[:2] != date.fromisoformat(day).isocalendar()[:2]
                )
                phases = active[nxt]
                for phase in phases:
                    updated[phase] = nxt == windows[phase][0] or day[:7] != nxt[:7]
                fresh = [phase for phase in phases if updated[phase]]
                if weekly or fresh:
                    ranked = {}
                    for board, is_gem in zip(BOARDS, (False, True)):
                        side = f.loc[f.growth.eq(is_gem)]
                        if weekly:
                            gate[board] = next_gate(side.loc[side.eligible, "r120"], gate[board])
                        if fresh:
                            ranked[board], scores = monthly_watches(side, amount_history)
                            ranked[board]["paused"] = Watch.make(Band((), ranked[board]["split"].band.keep))
                            if day[:7] != nxt[:7] and WINDOWS["long"][0] <= nxt <= WINDOWS["long"][1]:
                                for sort, score in scores.items():
                                    diagnostics.record(board, sort, side, score, seq, day)
                    for phase in fresh:
                        watches[phase] = ranked
                if phases:
                    need = covered_stocks(phases, watches, booked)
                    known = f.loc[
                        f.security_id.isin(need), ["security_id", "close", "avg_amount_20d_cny", "eligible"]
                    ]
                    prev = {row.security_id: row for row in known.itertuples(index=False)}
            write_month(booked, nw, ow)
            if month.endswith("-12"):
                print("已完成", month, flush=True)
    cols = ["board", "rule", "signal", "end", "candidates", "labeled", "neutral_n", "raw_ic", "neutral_ic"]
    pd.DataFrame(diagnostics.rows, columns=cols).to_csv(stage / "ic.csv", index=False)
    return {
        k: {"first": v[0], "last": v[-1], "days": len(v), "accounts": len(booked[k])}
        for k, v in windows.items()
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", required=True)
    parser.parse_args()
    validate_economic_formula("rolling_mean(amount_cny, 20) / lag(rolling_mean(amount_cny, 100), 20)")
    validate_economic_formula("log(close_post / lag(close_post, 120))")
    paths = pins()
    old = read_json(PRIOR / "receipt.json")
    inputs = {k: [sha256(p) for p in pair] for k, pair in paths.items()}
    if any(inputs[k] != old["inputs"][k] for k in ("daily", "minutes")):
        raise ValueError("本轮须沿用同一批已核对的行情")
    files = [
        HERE / p
        for p in (
            "iteration.py",
            "iteration_protocol.md",
            "rotation.py",
            "run.py",
            "signals.py",
            "sources.py",
        )
    ]
    files.extend(OLD / p for p in ("basket.py", "portfolio.py", "prepare.py", "common.py"))
    files.append(ROOT / "src/quant_core/research_stats.py")
    inputs["code"] = {p.relative_to(ROOT).as_posix(): sha256(p) for p in files}
    inputs["prior_result"] = sha256(PRIOR / "outcome.json")
    version = fingerprint(inputs)[:16]
    dest = OUT / version
    if not dest.exists():
        with TemporaryDirectory(dir=OUT) as tmp:
            stage = Path(tmp) / "release"
            stage.mkdir()
            windows = replay(stage, paths)
            outputs = {p.name: sha256(p) for p in stage.iterdir()}
            json_new(
                stage / "receipt.json",
                {"version": version, "inputs": inputs, "windows": windows, "outputs": outputs},
            )
            stage.rename(dest)
    receipt = read_json(dest / "receipt.json")
    if receipt["inputs"] != inputs or any(sha256(dest / f) != h for f, h in receipt["outputs"].items()):
        raise ValueError("迭代研究回执校验失败")
    print(dest, flush=True)


if __name__ == "__main__":
    main()
