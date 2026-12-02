"""Recompute the published September 1 prices, bounds and labels with the frozen trial."""

import argparse
from fractions import Fraction
from math import ceil, floor
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

import run as trial
from quant_core.config import load_settings
from quant_core.lake import sha256
from quant_core.minute_catalog import DERIVED, derived_partitions, partitions
from quant_core.minute_source import KIND
from quant_core.published_experiments import PublicationReader


def check(condition, message):
    if not condition:
        raise ValueError(message)


def bounds(cents, factor):
    """Use exact rational arithmetic and the original daily quotes at observed anchor prices."""
    prices, reverse = np.unique(cents, return_inverse=True)
    lo, hi = [], []
    half = Fraction(1, 2)
    for price in prices.tolist():
        anchor = factor["anchors"].get(price)
        lo.append(anchor if anchor is not None else ceil(price * factor["lower"] - half))
        hi.append(anchor if anchor is not None else floor(price * factor["upper"] + half))
    return tuple(np.asarray(a)[reverse].reshape(cents.shape) for a in (lo, hi))


def verify(settings):
    day = trial.TARGET
    entries = {p["day"]: p for p in partitions(settings, trial.DATES[0], trial.DATES[-1])}
    (derived,) = derived_partitions(settings, day, day)
    reader = PublicationReader(settings)
    record = reader.json(derived["ref"])
    study = reader.json(record["inputs"]["factor_trial"])
    check(record["inputs"]["source"] == entries[day]["ref"], "source partition changed")
    check(all(entries[d]["ref"] == study["partitions"][d] for d in trial.DATES), "control dates changed")
    check(sha256(Path(trial.__file__)) == study["code_sha256"], "trial code changed")
    check(record["inputs"]["method"] == "short_grid", "unexpected factor selection")
    path = reader.file(record["files"][DERIVED])
    fields = trial.FIELDS
    with duckdb.connect(config={"threads": 1, "memory_limit": "750MB"}) as db:
        original, factors, _ = trial.prepare_daily(settings, db, reader, entries[day])
        check(original["statistics"]["post"]["raw_rows"] == 0, "vendor source now has rows")
        cents, _ = trial.read_minutes(db, reader, day, original, factors)
        ids = pd.DataFrame(
            {
                "idx": range(len(factors)),
                "security_id": [f["security_id"] for f in factors],
                "stock_code": [f["stock_code"] for f in factors],
            }
        )
        db.register("ids", ids)
        cols = ["idx", "hour(bar_time)*60+minute(bar_time) minute_label"]
        for field in fields:
            for suffix in ("", "_lower", "_upper"):
                col = field + suffix
                cols.append(f"cast({col}*10000 as bigint) as {col}")
            cols.append(field + "_is_unique")
        data = db.execute(
            "select " + ",".join(cols) + " from read_parquet(?) b "
            "join ids using(security_id,stock_code) where trade_date=? order by idx,bar_time",
            [str(path), day],
        ).fetchnumpy()
    check(
        np.array_equal(data["idx"], np.repeat(np.arange(len(factors)), 240)), "different security keys"
    )
    check(np.all(data["minute_label"].reshape(-1, 240) == trial.MINUTES), "different minute keys")
    groups = [
        np.column_stack([data[p + suffix] for p in fields]).reshape(cents.shape)
        for suffix in ("", "_lower", "_upper", "_is_unique")
    ]
    del data
    price, lower, upper, unique = groups
    method = trial.METHODS.index("short_grid")
    for i, factor in enumerate(factors):
        models, spans = trial.rounded_estimates(cents[i], factor)
        lo, hi = bounds(cents[i], factor)
        for label, stored, expected in (
            ("price", price[i], models[method]),
            ("lower", lower[i], lo),
            ("upper", upper[i], hi),
            ("unique", unique[i], spans == 0),
        ):
            check(np.array_equal(stored, expected), f"{factor['stock_code']} {label} mismatch")
    stats = record["statistics"]
    for k, field in enumerate(fields):
        check(int(unique[:, :, k].sum()) == stats["by_field"][field]["unique"], "field count mismatch")
    check(bool(np.all((upper - lower)[~unique] == 1)), "estimated price span exceeds one tick")
    check(int(unique.all(axis=2).sum()) == stats["unique_ohlc_bars"], "whole-bar count mismatch")
    return record


def report(record):
    s = record["statistics"]
    lines = [
        "# 2026-09-01 推算后复权分钟价验收",
        "",
        f"{s['securities']:,} 只股票各有 240 根，共 {s['rows']:,} 根。另有 {s['excluded_suspended']} 只当日停牌。",
        "每只股票的分钟开、高、低、收汇总后均与当日后复权日线四价吻合。供应商后复权分钟原表当日为零行。",
        "",
        "| 价格 | 可唯一确定 | 估算 |",
        "| --- | ---: | ---: |",
    ]
    for field, label in zip(trial.FIELDS, "开高低收"):
        n = s["by_field"][field]
        lines.append(f"| {label} | {n['unique']:,} | {n['estimated']:,} |")
    lines.extend(
        [
            f"| 合计 | {s['unique_prices']:,} | {s['estimated_prices']:,} |",
            "",
            f"四价均唯一的有 {s['unique_ohlc_bars']:,} 根，其余 {s['other_bars']:,} 根至少一价需要估算。",
            "每个估算价都有两个相邻候选值，相差 0.0001 元。单价唯一以同股当日一个正乘数、按四位小数就近取整为前提。",
            "",
            "从冻结的普通日线及后复权日线分别重建每只股票的因子范围，调用已做前后交易日对照的试验程序，"
            "独立计算每个分钟价。另用精确分数计算上下界。",
            f"{4*s['rows']:,} 个已存价格、各自的上下界和逐价标记均与独立计算一致。"
            "当日供应商分钟原价缺失，无法验证估算价中供应商实际会选择哪个值。",
            "因子需要当日完整日线四价，收盘后方可使用。",
            "",
            f"推算版本 `{record['version']}`",
            "",
            f"计算清单 `{record['inputs']['factor_trial']['path']}`",
            "",
            f"分钟价格文件 SHA-256 `{record['files'][DERIVED]['sha256']}`",
            "",
        ]
    )
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write", action="store_true", help="also save the verification in local reports"
    )
    args = parser.parse_args()
    settings = load_settings()
    result = verify(settings)
    body = report(result)
    if args.write:
        folder = settings.reports / KIND / "derived_post" / trial.TARGET / result["version"]
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / "验收记录.md"
        if not target.exists():
            with target.open("x", encoding="utf8", newline="\n") as output:
                output.write(body)
        check(target.read_text(encoding="utf8") == body, "existing verification report differs")
        print(target)
    print(body)
