"""Replay six fixed moving-average overlays on two separately funded stock sleeves."""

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
from iteration import BOARDS, covered_stocks, monthly_watches, next_gate, study_windows, write_month
from portfolio import NAV, ORDERS, venue
from run import IC, WINDOWS, pins
from signals import Equities, Watch
from quant_core.research_stats import validate_economic_formula


PREVIOUS = OUT / "4be0cbf60498ec39"
REFERENCES = {
    "split": "原各半",
    "split_pause": "原各半＋宽度暂停",
    "shrink_pause": "缩量＋宽度暂停",
}
PARENT = {
    "ma200_pause": "split",
    "ma200_exit": "split",
    "cross_exit": "split",
    "stock60": "split",
    "stock60_ma200": "stock60",
    "shrink_breadth_ma200": "shrink_pause",
}
NAMES = {
    **REFERENCES,
    "ma200_pause": "板块 200 日线暂停买入",
    "ma200_exit": "板块 200 日线退出",
    "cross_exit": "板块 20/60 日双均线退出",
    "stock60": "个股 60 日线",
    "stock60_ma200": "个股 60 日线＋板块 200 日线暂停",
    "shrink_breadth_ma200": "缩量＋宽度暂停＋板块 200 日线暂停",
}


def economic_returns(frame):
    valid = frame.mark_ok & frame.close.gt(0) & frame.pre_close.gt(0)
    valid &= frame.volume_shares.gt(0) & frame.amount_cny.gt(0)
    changes = (frame.close / frame.pre_close.where(valid) - 1).where(valid)
    return pd.Series(changes.to_numpy(float), index=frame.security_id)


class BoardAverages:
    def __init__(self):
        self.constituents = pd.Index([])
        self.levels = deque(maxlen=200)
        self.breadth = self.above200 = self.cross = False

    def update(self, members, changes):
        returns = changes.reindex(self.constituents)
        coverage = float(returns.notna().mean()) if len(returns) else 0.0
        if len(returns) < 20 or coverage < 0.9:
            self.levels.clear()
            self.above200 = self.cross = False
        else:
            previous = self.levels[-1] if self.levels else 1.0
            self.levels.append(previous * (1 + returns.fillna(0).mean()))
        self.constituents = pd.Index(members)
        return coverage

    def decide(self, breadth_returns):
        levels = np.asarray(self.levels)
        self.breadth = next_gate(breadth_returns, self.breadth)
        self.above200 = len(levels) >= 200 and levels[-1] > levels.mean() * (1 + 1e-12)
        self.cross = len(levels) >= 60 and levels[-20:].mean() > levels[-60:].mean() * (1 + 1e-12)


def stock_distance(history):
    if len(history) < 60:
        return pd.Series(dtype=float)
    # A common rescaling of all 60 economic closes leaves the price/mean ratio unchanged.
    returns = pd.concat(history, axis=1, ignore_index=True).dropna()
    if returns.empty:
        return pd.Series(dtype=float)
    prices = np.cumprod(1 + returns.to_numpy(), axis=1)
    return pd.Series(prices[:, -1] / prices.mean(axis=1) - 1, index=returns.index)


def monthly_selection(side, amounts, distance):
    watches, _ = monthly_watches(side, amounts)
    base = watches["split"].band
    above = frozenset(distance.index[distance.gt(1e-12)])
    filtered = Watch.make(Band(tuple(s for s in base.entries if s in above), base.keep & above))
    return {
        "split": watches["split"],
        "shrink": watches["shrink"],
        "stock": filtered,
        "paused": Watch.make(Band((), base.keep)),
        "stock_paused": Watch.make(Band((), filtered.band.keep)),
    }


def selection(rule, watches, market):
    if rule in ("ma200_exit", "cross_exit"):
        active = market.above200 if rule == "ma200_exit" else market.cross
        return watches["split"], not active
    if rule in ("stock60", "stock60_ma200"):
        active = rule == "stock60" or market.above200
        return watches["stock" if active else "stock_paused"], False
    if rule in ("shrink_pause", "shrink_breadth_ma200"):
        active = market.breadth and (rule == "shrink_pause" or market.above200)
        return watches["shrink" if active else "paused"], False
    if rule == "split_pause":
        return watches["split" if market.breadth else "paused"], False
    if rule == "ma200_pause":
        return watches["split" if market.above200 else "paused"], False
    if rule == "split":
        return watches["split"], False
    raise ValueError(rule)


def books_for(phase):
    mode = "day" if phase in ("early", "long") else "minute"
    books = []
    for rule in NAMES:
        for capital in (30000, 100000):
            for stress in (False, True) if phase in ("long", "recent") else (False,):
                pair = [Equities("both", phase, rule, mode, capital // 2, stress=stress) for _ in BOARDS]
                for account in pair:
                    account.slots = 5
                    account.label = f"both/{phase}/{mode}/{rule}/{capital}/{account.tag}/0"
                books.append((rule, pair))
    return books


def replay(stage, paths):
    meta = {k: [read_json(path)["months"] for path in pair] for k, pair in paths.items()}
    days = [d for m in meta["daily"][0].values() for d in m["meta"]["days"]]
    if sorted(set(days)) != days or any(a.keys() != b.keys() for a, b in meta.values()):
        raise ValueError("两板月份或交易日日历异常")
    windows = study_windows(days)
    active = {day: [] for day in days}
    for phase, dates in windows.items():
        for day in dates:
            active[day].append(phase)
    following = dict(zip(days, days[1:]))
    weeks = {d: date.fromisoformat(d).isocalendar()[:2] for d in days}
    closeout = {p: set(d[-10:]) for p, d in windows.items()}
    booked = {p: books_for(p) for p in windows}
    watches, updated, previous = {}, {}, {}
    markets = {board: BoardAverages() for board in BOARDS}
    amounts, history = deque(maxlen=101), deque(maxlen=60)
    diagnostic = IC()
    signals = []
    with (
        gzip.open(stage / "nav.csv.gz", "wt", newline="", encoding="utf-8", compresslevel=2) as nf,
        gzip.open(stage / "orders.csv.gz", "wt", newline="", encoding="utf-8", compresslevel=2) as of,
    ):
        nw, ow = csv.writer(nf), csv.writer(of)
        nw.writerow(NAV)
        ow.writerow(ORDERS)
        for month in meta["daily"][0]:

            def load(lane):
                return [read_frame(p.parent, m[month]) for p, m in zip(paths[lane], meta[lane])]

            main, gem = load("daily")
            frame = pd.concat([main.assign(growth=False), gem.assign(growth=True)], ignore_index=True)
            minutes = {}
            if month in meta["minutes"][0]:
                minutes = dict(tuple(pd.concat(load("minutes")).groupby("trade_date", sort=False)))
            for day, f in frame.groupby("trade_date", sort=True):
                seq = int(f.session.iloc[0])
                if "recent" in active[day] and day not in minutes:
                    raise ValueError("分钟行情缺日 " + day)
                if active[day]:
                    needed = covered_stocks(active[day], watches, booked)
                    minute = minutes[day].drop(columns="trade_date") if day in minutes else None
                    bars = venue(f.loc[f.security_id.isin(needed)], minute)
                    for phase in active[day]:
                        for rule, pair in booked[phase]:
                            for board, account in zip(BOARDS, pair):
                                watch, exit_board = selection(rule, watches[phase][board], markets[board])
                                account.step(
                                    day,
                                    seq,
                                    previous,
                                    bars,
                                    watch,
                                    updated[phase],
                                    exit_board or day in closeout[phase],
                                    day == windows[phase][-1],
                                )
                if seq in diagnostic.wait:
                    diagnostic.measure(f, seq, day)
                nxt = following.get(day)
                if nxt is None:
                    continue
                changes = economic_returns(f)
                history.append(changes)
                amounts.append(pd.Series(f.avg_amount_20d_cny.to_numpy(), index=f.security_id))
                phases = active[nxt]
                for phase in phases:
                    updated[phase] = nxt == windows[phase][0] or day[:7] != nxt[:7]
                fresh = [p for p in phases if updated[p]]
                weekly = weeks[nxt] != weeks[day]
                distance = stock_distance(history) if fresh else None
                ranked = {}
                for board, is_gem in zip(BOARDS, (False, True)):
                    side = f.loc[f.growth.eq(is_gem)]
                    eligible = side.loc[side.eligible]
                    market = markets[board]
                    coverage = market.update(eligible.security_id, changes)
                    if weekly:
                        market.decide(eligible.r120)
                    if weekly or coverage < 0.90:
                        levels = np.asarray(market.levels)
                        signals.append(
                            (
                                day,
                                nxt,
                                board,
                                coverage,
                                len(levels),
                                market.breadth,
                                market.above200,
                                market.cross,
                                levels[-1] if len(levels) else None,
                                levels.mean() if len(levels) == 200 else None,
                            )
                        )
                    if fresh:
                        ranked[board] = monthly_selection(side, amounts, distance)
                        if day[:7] != nxt[:7] and WINDOWS["long"][0] <= nxt <= WINDOWS["long"][1]:
                            scores = distance.reindex(ranked[board]["split"].band.entries).dropna()
                            diagnostic.record(board, "stock60", side, scores, seq, day)
                for phase in fresh:
                    watches[phase] = ranked
                if phases:
                    needed = covered_stocks(phases, watches, booked)
                    cols = ["security_id", "close", "avg_amount_20d_cny", "eligible"]
                    known = f.loc[f.security_id.isin(needed), cols]
                    previous = {r.security_id: r for r in known.itertuples(index=False)}
            write_month(booked, nw, ow)
            if month.endswith("-12"):
                print("已回放至", month, flush=True)
    columns = ["board", "rule", "signal", "end", "candidates", "labeled", "neutral_n", "raw_ic", "neutral_ic"]
    pd.DataFrame(diagnostic.rows, columns=columns).to_csv(stage / "ic.csv", index=False)
    columns = [
        "signal_date",
        "effective_date",
        "board",
        "coverage",
        "history",
        "breadth",
        "above200",
        "cross20_60",
        "level",
        "ma200",
    ]
    pd.DataFrame(signals, columns=columns).to_csv(stage / "board_signals.csv", index=False)
    return {
        p: {"first": d[0], "last": d[-1], "days": len(d), "accounts": len(booked[p])}
        for p, d in windows.items()
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", required=True)
    parser.parse_args()
    for formula in (
        "close_post / rolling_mean(close_post, 60)",
        "close_post / rolling_mean(close_post, 200)",
        "rolling_mean(close_post, 20) / rolling_mean(close_post, 60)",
    ):
        validate_economic_formula(formula)
    paths = pins()
    prior = read_json(PREVIOUS / "receipt.json")
    inputs = {k: [sha256(p) for p in pair] for k, pair in paths.items()}
    if any(inputs[k] != prior["inputs"][k] for k in paths):
        raise ValueError("均线测试须使用同一份冻结行情")
    code = {rel: sha256(ROOT / rel) for rel in prior["inputs"]["code"]}
    if code != prior["inputs"]["code"]:
        raise ValueError("上轮交易代码指纹已变化")
    for p in (Path(__file__), HERE / "moving_average_protocol.md"):
        code[p.relative_to(ROOT).as_posix()] = sha256(p)
    inputs.update(code=code, previous=sha256(PREVIOUS / "outcome.json"))
    version = fingerprint(inputs)[:16]
    dest = OUT / version
    if not dest.exists():
        with TemporaryDirectory(dir=OUT) as tmp:
            stage = Path(tmp) / "release"
            stage.mkdir()
            windows = replay(stage, paths)
            outputs = {p.name: sha256(p) for p in stage.iterdir()}
            json_new(
                stage / "receipt.json", dict(version=version, inputs=inputs, windows=windows, outputs=outputs)
            )
            stage.rename(dest)
    receipt = read_json(dest / "receipt.json")
    if receipt["inputs"] != inputs or any(sha256(dest / f) != h for f, h in receipt["outputs"].items()):
        raise ValueError("均线研究回执不符")
    print(dest, flush=True)


if __name__ == "__main__":
    main()
