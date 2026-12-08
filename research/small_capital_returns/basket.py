"""One predeclared portfolio construction using the already tested low-amount signal."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from common import HERE, STUDY, fingerprint, json_new, read_json, sha256
from portfolio import ARMS, Account, stable_order
from simulate import accounts, locate, replay

BASKET = {"basket": "低成交额分散十只"}


@dataclass(frozen=True)
class Band:
    entries: tuple
    keep: frozenset


def rank_basket(frame, rule):
    if rule != "basket":
        raise ValueError(rule)
    f = frame.loc[frame.eligible, ["security_id", "avg_amount_20d_cny"]].sort_values(["avg_amount_20d_cny", "security_id"])
    frac = np.arange(1, len(f) + 1) / max(1, len(f))
    keep = frozenset(f.security_id.loc[frac <= .15])
    selected = (frac > .01) & (frac <= .10)
    ids = f.security_id.to_numpy()[selected]
    frac = frac[selected]
    bins = np.clip(np.floor((frac - .01) / .009).astype(int), 0, 9)
    order = pd.DataFrame({"sid":ids, "bin":bins, "distance": np.abs(frac - (.01 + (bins + .5) * .009))})
    order = order.sort_values(["bin", "distance", "sid"])
    order["within_bin"] = order.groupby("bin").cumcount()
    return {0: Band(tuple(order.sort_values(["within_bin", "bin"]).sid), keep),
            **{arm: Band(tuple(sorted(ids, key=lambda sid: stable_order(sid, arm))), keep) for arm in ARMS[1:]}}


class BasketAccount(Account):
    def plan(self, previous, watch, refresh, drain):
        if refresh:
            for sid, p in self.hold.items():
                if sid not in watch.keep:
                    p.exiting = True
        return super().plan(previous, watch.entries, False, drain)


def basket_accounts(phase):
    result = []
    for cfg in accounts(phase, names=BASKET, weekly=set(), early_rules=BASKET):
        a = BasketAccount(phase, cfg.rule, cfg.mode, cfg.principal, cfg.arm, cfg.stress)
        a.slots = 10
        result.append(a)
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--daily", type=Path)
    p.add_argument("--minutes", type=Path)
    p.add_argument("--write", action="store_true", required=True)
    args = p.parse_args()
    dm, mm = args.daily or locate("daily"), args.minutes or locate("minutes")
    inputs = {"daily": {"dir": dm.parent.name, "sha256": sha256(dm)}, "minutes": {"dir": mm.parent.name, "sha256": sha256(mm)},
              "code": {f: sha256(HERE/f) for f in ("common.py", "prepare.py", "portfolio.py", "simulate.py", "protocol.md", "basket_protocol.md", "basket.py")}}
    version = fingerprint(inputs)[:16]
    dest = STUDY / version
    STUDY.mkdir(exist_ok=True, parents=True)
    if not dest.exists():
        with TemporaryDirectory(dir=STUDY) as tmp:
            stage = Path(tmp) / "result"
            stage.mkdir()
            windows = replay(stage, dm, mm, basket_accounts, rank_basket, set())
            files = {f: sha256(stage/f) for f in ("nav.csv.gz", "orders.csv.gz")}
            json_new(stage/"receipt.json", {"version":version, "study":"basket", "inputs":inputs, "windows":windows, "files":files})
            stage.rename(dest)
    result = read_json(dest/"receipt.json")
    if result["inputs"] != inputs or any(sha256(dest/f) != h for f, h in result["files"].items()):
        raise ValueError("分散组合回执不一致")
    print(dest, flush=True)


if __name__ == "__main__":
    main()
