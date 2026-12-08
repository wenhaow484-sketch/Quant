"""Replay fixed close-of-day instructions against independent physical-liquidity models."""
from __future__ import annotations

import argparse
import csv
from datetime import date
import gzip
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from common import CACHE, FIRST, HERE, LAST, RECENT, STUDY, fingerprint, json_new, read_frame, read_json, sha256
from portfolio import ARMS, NAV, NAMES, ORDERS, WEEKLY, Account, ranked, venue

PERIODS = {"early": ("2013-01-01", "2020-12-31"), "long": (FIRST, LAST), "recent": (RECENT, LAST)}


def accounts(phase, names=NAMES, weekly=WEEKLY, early_rules=(*WEEKLY, "momentum")):
    out = []
    for rule in names:
        if phase == "early":
            if rule in early_rules:
                out.extend(Account(phase, rule, "day", 100000, arm) for arm in ARMS)
        else:
            mode = "day" if phase == "long" else "minute"
            out.extend(Account(phase, rule, mode, 100000, arm) for arm in ARMS)
            out.extend(Account(phase, rule, mode, cash, stress=stress)
                       for cash, stress in ((30000, False), (30000, True), (100000, True)))
            out.append(Account(phase, rule, "auction", 100000))
            if phase == "recent":
                out.append(Account(phase, rule, "day", 100000))
    for a in out:
        a.slots = 4 if a.rule in weekly else 8
    return out


def locate(lane):
    options = sorted(CACHE.glob(lane + "-*/manifest.json"))
    # Refuse an ambiguous input version on reruns. Accept explicit paths on the CLI instead.
    if len(options) != 1:
        raise ValueError(f"请通过 --{lane} 指定一个已核准的分区清单，发现 {len(options)} 份")
    return options[0]


def checked_manifest(path):
    doc = read_json(path)
    if fingerprint(doc["months"]) != doc["months_hash"]:
        raise ValueError("月分区指纹不符")
    return doc


def replay(stage, dm, mm, factory=accounts, ranker=ranked, weekly=WEEKLY):
    daily, minutes = checked_manifest(dm), checked_manifest(mm)
    dates = sorted(d for ref in daily["months"].values() for d in ref["meta"]["days"])
    schedules = {p: [d for d in dates if start <= d <= end] for p, (start, end) in PERIODS.items()}
    if len(schedules["recent"]) != 525 or schedules["long"][0] != FIRST or schedules["recent"][-1] != LAST:
        raise ValueError("区间与冻结的交易日历不符")
    for win in schedules.values():
        if len(win) != len(set(win)):
            raise ValueError("重复交易日")
    sets = {p: set(v) for p, v in schedules.items()}
    drains = {p: set(v[-10:]) for p, v in schedules.items()}
    all_accts = {p: factory(p) for p in PERIODS}
    watches = {p: {} for p in PERIODS}
    first = dates[dates.index(schedules["early"][0]) - 1]
    prev, prev_rows, yesterday = None, None, None
    with (gzip.open(stage / "nav.csv.gz", "wt", encoding="utf-8", newline="") as nav,
          gzip.open(stage / "orders.csv.gz", "wt", encoding="utf-8", newline="") as orders):
        nw, ow = csv.writer(nav), csv.writer(orders)
        nw.writerow(NAV)
        ow.writerow(ORDERS)
        for month, ref in sorted(daily["months"].items()):
            if month < first[:7]:
                continue
            raw = read_frame(dm.parent, ref)
            mdates = {}
            if month in minutes["months"]:
                minute = read_frame(mm.parent, minutes["months"][month])
                mdates = dict(tuple(minute.groupby("trade_date", sort=False)))
            for day, daily_frame in raw.groupby("trade_date", sort=True):
                if day < first:
                    continue
                active = [p for p in sets if day in sets[p]]
                if active:
                    sd, td = date.fromisoformat(yesterday), date.fromisoformat(day)
                    week_update = sd.isocalendar()[:2] != td.isocalendar()[:2]
                    month_update = yesterday[:7] != day[:7]
                    if "recent" in active and day not in mdates:
                        raise ValueError("缺少该日分钟成交量 " + day)
                    m = mdates[day].drop(columns="trade_date") if day in mdates else None
                    bars = venue(daily_frame, m)
                    seq = int(daily_frame.session.iloc[0])
                    daily_rank = {}
                    for phase in active:
                        fresh = day == schedules[phase][0]
                        for acc in all_accts[phase]:
                            update = fresh or (week_update if acc.rule in weekly else month_update)
                            if update and acc.rule not in daily_rank:
                                daily_rank[acc.rule] = ranker(prev, acc.rule)
                            if update:
                                watches[phase][acc.rule] = daily_rank[acc.rule]
                            w = watches[phase][acc.rule][acc.arm]
                            acc.step(day, seq, prev_rows, bars, w, update, day in drains[phase],
                                     day == schedules[phase][-1])
                prev, yesterday = daily_frame, day
                fields = ["security_id", "close", "avg_amount_20d_cny", "eligible"]
                prev_rows = {r.security_id: r for r in prev[fields].itertuples(index=False, name="Known")}
            for group in all_accts.values():
                for acc in group:
                    nw.writerows(acc.nav)
                    ow.writerows(acc.orders)
                    acc.nav.clear()
                    acc.orders.clear()
            if month.endswith(("-06", "-12")):
                print("账户已核对至", month, flush=True)
    return {p: {"first": v[0], "last": v[-1], "days": len(v), "accounts": len(all_accts[p])}
            for p, v in schedules.items()}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--daily", type=Path)
    p.add_argument("--minutes", type=Path)
    p.add_argument("--study", choices=("initial", "reversal"), default="initial")
    p.add_argument("--write", action="store_true", required=True)
    args = p.parse_args()
    dm, mm = args.daily or locate("daily"), args.minutes or locate("minutes")
    inputs = {"daily": {"dir": dm.parent.name, "sha256": sha256(dm)},
              "minutes": {"dir": mm.parent.name, "sha256": sha256(mm)},
              "code": {f: sha256(HERE / f) for f in ("protocol.md", "prepare.py", "common.py", "portfolio.py", "simulate.py")}}
    factory, ranker, weekly = accounts, ranked, WEEKLY
    if args.study == "reversal":
        from functools import partial
        from reversal import REVERSAL, REV_WEEKLY, reversal_rank
        factory, ranker, weekly = partial(accounts, names=REVERSAL, weekly=REV_WEEKLY, early_rules=REVERSAL), reversal_rank, REV_WEEKLY
        inputs["code"].update({f: sha256(HERE / f) for f in ("reversal.py", "reversal_protocol.md")})
    version = fingerprint(inputs)[:16]
    STUDY.mkdir(parents=True, exist_ok=True)
    dest = STUDY / version
    if not dest.exists():
        with TemporaryDirectory(dir=STUDY) as tmp:
            stage = Path(tmp) / "result"
            stage.mkdir()
            windows = replay(stage, dm, mm, factory, ranker, weekly)
            files = {f: sha256(stage / f) for f in ("nav.csv.gz", "orders.csv.gz")}
            json_new(stage / "receipt.json", {"version": version, "study": args.study, "inputs": inputs, "windows": windows, "files": files})
            stage.rename(dest)
    receipt = read_json(dest / "receipt.json")
    if receipt["inputs"] != inputs or any(sha256(dest / f) != h for f, h in receipt["files"].items()):
        raise ValueError("回测结果指纹不符")
    print(dest, flush=True)


if __name__ == "__main__":
    main()
