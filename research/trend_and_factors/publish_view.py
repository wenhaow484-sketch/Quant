"""Publish a local display snapshot from a sealed, reconciled stock study."""

import argparse
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from sources import read_json, sha256
from signals import NAMES
from review import key
from quant_core.stock_trend_snapshot import trend_snapshot_digest, trend_snapshot_path


def display_rows(d, names, scopes):
    rows = []
    for scope in scopes:
        for cap in (100000, 30000):
            for rule, label in names.items():
                k = key(scope, "long", rule, cap)
                r = key(scope, "recent", rule, cap)
                l, m = d["accounts"][k], d["accounts"][r]
                st = d["accounts"][key(scope, "recent", rule, cap, "stress")]
                rows.append(
                    dict(
                        scope=scope,
                        capital=cap,
                        rule=label,
                        cagr=l["cagr"],
                        dd=l["dd"],
                        cash=l["cash_share"],
                        recent=m["total"],
                        recent_dd=m["dd"],
                        stress=st["total"],
                        gem=l["gem_buy_share"],
                        fills=d["capacity"][r],
                        benchmark=d["references"][r]["total"] if cap == 100000 else None,
                    )
                )
    return rows


def publish(folder, rotation):
    from rotation import RULES

    rows = []
    versions = []
    hashes = []
    first = read_json(folder / "receipt.json")
    for path, names, scopes in ((folder, NAMES, ("both", "main")), (rotation, RULES, ("both",))):
        d = read_json(path / "outcome.json")
        receipt = read_json(path / "receipt.json")
        if d["version"] != receipt["version"] or any(
            sha256(path / f) != h for f, h in receipt["outputs"].items()
        ):
            raise ValueError("发布物与账户回执不匹配")
        rows.extend(display_rows(d, names, scopes))
        versions.append(d["version"])
        hashes.append(sha256(path / "outcome.json"))
    data = {
        "format": 1,
        "version": " / ".join(versions),
        "cutoff": first["windows"][-1]["last"],
        "outcome_sha": trend_snapshot_digest({"sources": hashes}),
        "rows": rows,
        "trials": d["family_n"],
    }
    write_snapshot(trend_snapshot_path(), data, folders=(folder,rotation))


def write_snapshot(dest, data, *, folders):
    from quant_core.experiments.trends import publish_trend
    from quant_core.config import load_settings
    publish_trend(load_settings(),dest.stem,data,folders)
    dest.parent.mkdir(parents=True, exist_ok=True)
    obj = {"data": data, "sha256": trend_snapshot_digest(data)}
    with NamedTemporaryFile("w", encoding="utf-8", dir=dest.parent, delete=False) as f:
        tmp = Path(f.name)
        json.dump(obj, f, ensure_ascii=False, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    try:
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)
    print(dest)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("folder", type=Path)
    p.add_argument("rotation", type=Path)
    p.add_argument("--write", required=True, action="store_true")
    args = p.parse_args()
    publish(args.folder, args.rotation)
