"""Test same-day post-adjustment factors against two observed sessions. The missing date has no labels."""

from __future__ import annotations

import argparse
from fractions import Fraction
import json
from pathlib import Path
import sys

import duckdb
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from quant_core.bulk_month import fingerprint
from quant_core.config import load_settings
from quant_core.lake import json_new, parquet_new, sha256
from quant_core.locking import exclusive_file_lock
from quant_core.market_factor_store import update_pointer, write_object
from quant_core.market_month import file_reference
from quant_core.minute_catalog import partitions
from quant_core.minute_quality import load_comparison, receipt_files
from quant_core.minute_source import DAILY_POST, KIND, day_reference
from quant_core.published_experiments import PublicationReader


DATES = ("2026-08-31", "2026-09-01", "2026-09-02")
TARGET = DATES[1]
FIELDS = ("open", "high", "low", "close")
EPS = 1e-8
MINUTES = np.r_[np.arange(571, 691), np.arange(781, 901)]
METHODS = ("close", "four", "six_grid", "short_grid")


def grid_candidates(lower, upper, middle, scale):
    first = -((-lower.numerator * scale) // lower.denominator)
    last = (upper.numerator * scale) // upper.denominator
    if first > last:
        return 0, None
    numerator = min(last, max(first, nearest(middle, scale)))
    return last - first + 1, Fraction(numerator, scale)


def grid(values, scale):
    ticks = np.rint(values * scale).astype(np.int64)
    if np.max(np.abs(values - ticks / scale)) >= 1e-9:
        raise ValueError(f"price off the 1/{scale} grid")
    return ticks


def prepare_daily(settings, db, reader, part):
    day = part["day"]
    manifest = reader.json(part["ref"])
    inputs = manifest["inputs"]
    plain = day_reference(settings, day, inputs["source"])
    load_comparison(db, receipt_files(settings, inputs["daily_post"], DAILY_POST), day)
    adjusted = db.sql("select * from post_daily").df()
    db.sql("drop table post_daily")
    coverage = db.execute(
        "select security_id,stock_code,status from read_parquet(?) where adjustment='plain'",
        [str(reader.file(manifest["files"]["coverage"]))],
    ).df()
    daily = plain.merge(
        adjusted, on="stock_code", validate="one_to_one", how="left", suffixes=("_plain", "_adj")
    )
    daily = daily.merge(coverage, on=["security_id", "stock_code"], validate="one_to_one", how="left")
    if daily.status.isna().any() or len(daily) != manifest["statistics"]["plain"]["expected"]:
        raise ValueError("unresolved daily universe")
    daily = daily.loc[daily.status == "accepted"].sort_values("security_id").reset_index(drop=True)
    if (
        not daily.n.eq(1).all()
        or daily.is_suspended.any()
        or daily.identity_warning.any()
        or daily.security_id.duplicated().any()
    ):
        raise ValueError("missing or ambiguous factor input")
    x = daily[[k + "_plain" for k in FIELDS]].to_numpy(np.float64)
    y = daily[[k + "_adj" for k in FIELDS]].to_numpy(np.float64)
    if not np.isfinite(x).all() or not np.isfinite(y).all() or np.min(x) <= 0 or np.min(y) <= 0:
        raise ValueError("invalid daily price")
    cents = grid(x, 100)
    finer = (np.abs(y - np.rint(y * 10000) / 10000) >= 1e-9).any(axis=1)
    rounded = not np.any(finer)
    factors = []
    for i, row in enumerate(daily.itertuples(index=False)):
        d = dict(
            security_id=row.security_id, stock_code=row.stock_code, close_factor=float(y[i, 3] / x[i, 3])
        )
        if rounded:
            ticks = grid(y[i], 10000)
            anchors = dict(zip(cents[i].tolist(), ticks.tolist()))
            if any(anchors[int(p)] != int(v) for p, v in zip(cents[i], ticks)):
                raise ValueError("inconsistent prices at equal daily ticks")
            # Units here are adjusted 0.0001-yuan ticks per ordinary cent.
            lower = max(Fraction(2 * v - 1, 2 * p) for p, v in anchors.items())
            upper = min(Fraction(2 * v + 1, 2 * p) for p, v in anchors.items())
            if lower > upper:
                raise ValueError("four daily prices exclude a common factor")
            middle = (lower + upper) / 2
            lo, hi, mid = lower / 100, upper / 100, middle / 100
            six_count, six = grid_candidates(lo, hi, mid, 10**6)
            chosen = None
            for decimals in range(7):
                _, chosen = grid_candidates(lo, hi, mid, 10**decimals)
                if chosen is not None:
                    break
            d.update(
                anchors=anchors,
                lower=lower,
                upper=upper,
                middle=middle,
                close_ratio=Fraction(int(ticks[3]), int(cents[i, 3])),
                four_factor=float(mid),
                grid_count=six_count,
                short_decimals=decimals if chosen is not None else None,
                six_ratio=100 * (six if six is not None else mid),
                short_ratio=100 * (chosen if chosen is not None else mid),
            )
        else:
            # All four original daily quotes contribute with no prior decimal truncation.
            d["four_factor"] = float(x[i].dot(y[i]) / x[i].dot(x[i]))
        factors.append(d)
    six_from_close = np.rint(y[:, 3] / x[:, 3] * 10**6) / 10**6
    exact_six = np.max(np.abs(x * six_from_close[:, None] - y), axis=1) <= EPS
    info = dict(
        universe=len(plain),
        suspended=int(plain.is_suspended.sum()),
        securities=len(daily),
        finer_daily_securities=int(finer.sum()),
        rounded_daily=rounded,
        six_decimals_reproduces_daily_without_rounding=int(exact_six.sum()),
    )
    return manifest, factors, info


def read_minutes(db, reader, day, manifest, factors):
    ids = pd.DataFrame(
        {
            "idx": np.arange(len(factors), dtype=np.int32),
            "security_id": [r["security_id"] for r in factors],
            "stock_code": [r["stock_code"] for r in factors],
        }
    )
    db.register("factor_ids", ids)
    cols = ["f.idx", "extract(hour from o.bar_time)*60+extract(minute from o.bar_time) minute_label"]
    cols.extend("o." + k + " x_" + k for k in FIELDS)
    files = [str(reader.file(manifest["files"]["plain"]))]
    joins = "from read_parquet(?) o join factor_ids f using(security_id,stock_code)"
    if day != TARGET:
        joins += (
            " left join read_parquet(?) p using(security_id,stock_code,trade_date,bar_time,frequency)"
        )
        cols.extend("p." + k + " y_" + k for k in FIELDS)
        files.append(str(reader.file(manifest["files"]["post"])))
    sql = "select " + ",".join(cols) + " " + joins + " where o.trade_date=? order by f.idx,o.bar_time"
    arrays = db.execute(sql, [*files, day]).fetchnumpy()
    n = len(ids)
    if not np.array_equal(arrays["idx"], np.repeat(np.arange(n), 240)):
        raise ValueError("unmatched ordinary keys, duplicate labels or incomplete sessions")
    if not np.all(arrays["minute_label"].reshape(n, 240) == MINUTES):
        raise ValueError("unexpected minute keys")

    def prices(prefix):
        values = np.ma.column_stack([arrays[prefix + k] for k in FIELDS])
        if np.ma.getmaskarray(values).any() or not np.isfinite(values.data).all() or values.min() <= 0:
            raise ValueError("missing, nonfinite or nonpositive minute price")
        return values.data.reshape(n, 240, 4)

    ordinary = grid(prices("x_"), 100)
    official = prices("y_") if day != TARGET else None
    if official is not None and official.shape[0] * 240 != manifest["statistics"]["post"]["rows"]:
        raise ValueError("reported post population differs from scored prices")
    db.unregister("factor_ids")
    return ordinary, official


def nearest(ratio, p):
    return (2 * p * ratio.numerator + ratio.denominator) // (2 * ratio.denominator)


def rounded_estimates(cents, factor):
    unique, reverse = np.unique(cents, return_inverse=True)
    close_ticks, four_ticks, six_ticks, short_ticks, spans = [], [], [], [], []
    lo, hi, mid = factor["lower"], factor["upper"], factor["middle"]
    for price in unique:
        p = int(price)
        close_ticks.append(nearest(factor["close_ratio"], p))
        if p in factor["anchors"]:
            four_ticks.append(factor["anchors"][p])
            six_ticks.append(factor["anchors"][p])
            short_ticks.append(factor["anchors"][p])
            spans.append(0)
        else:
            # Include either tie convention at the limits. A zero span identifies one possible quote.
            low = -((lo.denominator - 2 * p * lo.numerator) // (2 * lo.denominator))
            high = (2 * p * hi.numerator + hi.denominator) // (2 * hi.denominator)
            four_ticks.append(nearest(mid, p))
            six_ticks.append(nearest(factor["six_ratio"], p))
            short_ticks.append(nearest(factor["short_ratio"], p))
            if any(not low <= ticks[-1] <= high for ticks in (four_ticks, six_ticks, short_ticks)):
                raise ValueError("predicted price outside rounding interval")
            spans.append(high - low)

    def expand(v):
        return np.asarray(v, dtype=np.int64)[reverse].reshape(cents.shape)

    return [expand(v) for v in (close_ticks, four_ticks, six_ticks, short_ticks)], expand(spans)


def score(record, name, err, official):
    matches = err <= EPS
    record.update({name + "_match_" + field: int(matches[:, i].sum()) for i, field in enumerate(FIELDS)})
    record[name + "_match_prices"] = int(matches.sum())
    record[name + "_match_bars"] = int(matches.all(axis=1).sum())
    record[name + "_whole_stock"] = int(matches.all())
    record[name + "_total_error"] = float(err.sum())
    record[name + "_max_error"] = float(err.max())
    record[name + "_max_bp"] = float((10000 * err / official).max())


def evaluate(db, reader, day, prepared):
    manifest, factors, info = prepared
    cents, official = read_minutes(db, reader, day, manifest, factors)
    rounded = info["rounded_daily"]
    reference_ticks = grid(official, 10000) if official is not None and rounded else None
    rows = []
    for i, factor in enumerate(factors):
        record = dict(
            day=day,
            stock_code=factor["stock_code"],
            security_id=factor["security_id"],
            close_factor=factor["close_factor"],
            four_factor=factor["four_factor"],
        )
        if rounded:
            estimates, spans = rounded_estimates(cents[i], factor)
            certain = spans == 0
            record.update(
                factor_lower=float(factor["lower"]) / 100,
                factor_upper=float(factor["upper"]) / 100,
                grid_candidate_count=factor["grid_count"],
                short_decimals=factor["short_decimals"],
                six_factor=float(factor["six_ratio"]) / 100,
                short_factor=float(factor["short_ratio"]) / 100,
                unique_prices=int(certain.sum()),
                unique_bars=int(certain.all(axis=1).sum()),
                unique_stock=int(certain.all()),
                max_span=int(spans.max()),
            )
            if reference_ticks is not None:
                errors = [np.abs(estimate - reference_ticks[i]) / 10000 for estimate in estimates]
                record["unique_price_violations"] = int(
                    np.count_nonzero(certain & (estimates[1] != reference_ticks[i]))
                )
        elif official is not None:
            p = cents[i] / 100
            errors = [np.abs(p * factor[key] - official[i]) for key in ("close_factor", "four_factor")]
            # The high-precision daily source needs no discrete-factor guess.
            errors.extend([errors[1], errors[1]])
        if official is not None:
            for name, error in zip(METHODS, errors):
                score(record, name, error, official[i])
        rows.append(record)
    table = pd.DataFrame(rows)
    summary = dict(**info, bars=len(rows) * 240, price_points=len(rows) * 960)
    if rounded:
        summary.update(
            {k: int(table[k].sum()) for k in ("unique_prices", "unique_bars", "unique_stock")}
        )
        summary["max_span_in_last_decimal"] = int(table.max_span.max())
        summary["unique_six_factor_securities"] = int(table.grid_candidate_count.eq(1).sum())
        summary["no_six_factor_securities"] = int(table.grid_candidate_count.eq(0).sum())
        if official is not None:
            summary["unique_price_violations"] = int(table.unique_price_violations.sum())
    if official is not None:
        for name in METHODS:
            totals = {
                key: int(table[name + "_" + key].sum())
                for key in ("match_prices", "match_bars", "whole_stock", *("match_" + f for f in FIELDS))
            }
            totals.update(
                mean_abs_error=float(table[name + "_total_error"].sum() / summary["price_points"]),
                max_abs_error=float(table[name + "_max_error"].max()),
                max_relative_bp=float(table[name + "_max_bp"].max()),
            )
            summary[name] = totals
    return table, summary


def percent(n, total):
    return f"{100*n/total:.2f}%"


def report_text(results):
    names = {
        "close": "当日收盘比值",
        "four": "四价区间中点",
        "six_grid": "相容的六位小数因子中取最靠近中点的值",
        "short_grid": "四价约束下优先较短小数因子",
    }
    notes = [
        "# 用日线推算后复权分钟价",
        "",
        "2026 年 8 月 31 日和 9 月 2 日用供应商真实后复权分钟线作对照。9 月 1 日只计算可推算范围。普通与后复权分钟行情表只读，本研究写入 0 根正式行情。",
        "",
        "## 与已有分钟线对照",
        "",
        "| 日期 | 方法 | 对上的价格值 | 四价全部对上的分钟线 | 全天 240 根都对上的股票 | 最大绝对价差 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for date in (DATES[0], DATES[2]):
        s = results[date]
        for method in METHODS if s["rounded_daily"] else ("close", "four"):
            m = s[method]
            notes.append(
                f"| {date} | {names[method] if s['rounded_daily'] or method=='close' else '按原始日线精度联合四价估计'} | "
                f"{m['match_prices']:,} / {s['price_points']:,}（{percent(m['match_prices'],s['price_points'])}） | "
                f"{m['match_bars']:,} / {s['bars']:,}（{percent(m['match_bars'],s['bars'])}） | "
                f"{m['whole_stock']:,} / {s['securities']:,} | {m['max_abs_error']:.6g} 元 |"
            )
    a, t, b = [results[d] for d in DATES]
    notes.extend(
        [
            "",
            "价格值分别计开、高、低、收。整根匹配要求该分钟四个价都匹配。按稳定证券身份、代码、交易日、频率和分钟时间配对，两个验证日覆盖所有有合格普通分钟线的股票，每只 240 个互异交易分钟。停牌证券另列。",
            "",
            f"8 月 31 日有 {a['suspended']} 只停牌，后复权日线及用于比对的分钟价格均落在 0.0001 元精度上，预测结果按正数四舍五入到相同位数并比较整数价格刻度。9 月 2 日有 {b['suspended']} 只停牌，有 {b['finer_daily_securities']:,} 只可比股票的日价超过四位小数，保留原始精度，绝对误差在 0.00000001 元内视为相同。该日无需选择较短的小数因子。",
            "",
            "## 方法及误差来源",
            "",
            "只用同股当日普通日线、后复权日线的四价确定因子，三个日期的因子均在读取对照分钟价前算好。基线是后复权日收盘价除以普通日收盘价。先统一截短日线精度会低估 9 月 2 日的效果。",
            "",
            "日价保留四位的日期，每对四价都给出一个可能的因子区间。四个区间取交集。对于与普通日开、高、低、收重合的分钟价，直接用相应日价。其他价格分别试验区间中点、六位小数网格中靠近中点的因子，以及能落入交集、最少小数位的因子（最多六位，并列取最近中点）。高精度日期联合四价时，按普通和后复权的四对价格拟合过原点的单一乘数。",
            "",
            f"短小数是经验选择。9 月 2 日全部 {b['six_decimals_reproduces_daily_without_rounding']:,} 只股票的四个日价都能由至多六位小数的因子还原；每只股票的数值仍只用该股当日日线推算。已列出在同两个控制日比较过的各方法。供应商因子精度没有官方承诺，9 月 1 日缺少可用的后复权分钟真值。",
            "",
            "不限制因子的小数位数时，也能检测哪些价格由四个日价唯一确定。在同股当日共用一个乘数、供应商按最近的第四位小数取整的假设下，区间两端所有可能取值都给出同一价，才计作唯一；恰在半个价格刻度处允许两种取舍，日价锚点按已观测日价处理。",
            "",
            f"8 月 31 日有 {a['unique_prices']:,} 个价格值满足这个条件，与供应商逐项比对有 {a['unique_price_violations']} 处不符。",
            "",
            "## 9 月 1 日可恢复程度",
            "",
            f"日线名单共 {t['universe']:,} 只，{t['suspended']} 只停牌。{t['securities']:,} 只股票有合格普通分钟价和可用日线因子，共 {t['bars']:,} 根，按四价计 {t['price_points']:,} 个价格值。",
            "",
            f"按上述单因子、四位取整假设，{t['unique_prices']:,} 个价格值（{percent(t['unique_prices'],t['price_points'])}）可唯一确定。{t['unique_bars']:,} 根分钟线（{percent(t['unique_bars'],t['bars'])}）的四价均唯一。剩余 {t['bars']-t['unique_bars']:,} 根至少有一项有两个可能值，两值相隔 0.0001 元。当天没有官方分钟真值，一致率未知。",
            "",
            "应用于历史收益研究时，可把推算价及其确定程度作为独立来源。日线因子使用当天收盘后才齐全的信息。本试验只核验开高低收，成交量、成交额、笔数均未推算。",
            "",
            "[各方法及分字段指标](results.json) · [逐股因子、误差与可确定范围](per_security.parquet)",
        ]
    )
    return "\n".join(notes) + "\n"


def publish_note(settings, source, manifest, results):
    """Keep the supplier-gap evidence and attach the trial to its existing workbench note."""
    folder = settings.reports / KIND / "rechecks" / TARGET
    pointer = folder / "current.json"
    if not pointer.exists():
        return
    reader = PublicationReader(settings)
    with exclusive_file_lock(folder / "summary.lock", timeout=5):
        previous = json.loads(pointer.read_bytes())
        current = reader.json(previous)
        base_ref = current.get("base_source_note", previous)
        base = reader.json(base_ref)
        if (
            base["partition"] != source[TARGET]
            or base["adjustment"] != "post"
            or base["trade_date"] != TARGET
        ):
            raise ValueError("source-gap note and factor trial refer to different data")
        a, t, b = [results[d] for d in DATES]
        trial = (
            f"日线推算试验 · 8 月 31 日仅用收盘比值的整根匹配率为 {percent(a['close']['match_bars'],a['bars'])}，"
            f"四价约束加短小数经验规则为 {percent(a['short_grid']['match_bars'],a['bars'])}。"
            f"9 月 2 日按原始精度，用收盘比值还原的 {b['close']['match_bars']:,} 根全部匹配。"
            f"9 月 1 日有 {t['unique_bars']:,} / {t['bars']:,} 根在单因子与四位取整假设下四价均唯一。"
            "正式库保留供应商缺口。"
        )
        note = dict(
            base,
            base_source_note=base_ref,
            factor_trial=file_reference(settings, manifest),
            summary=base["summary"] + "\n\n" + trial,
        )
        ref = write_object(settings, folder / "versions", note)
        if ref != previous:
            update_pointer(pointer, ref)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write", action="store_true", help="save the study without writing minute prices"
    )
    args = parser.parse_args()
    settings = load_settings()
    reader = PublicationReader(settings)
    entries = {p["day"]: p for p in partitions(settings, DATES[0], DATES[-1])}
    if set(entries) != set(DATES):
        raise ValueError("the three expected date partitions are required")
    source = {d: entries[d]["ref"] for d in DATES}
    source_code = sha256(Path(__file__))
    version = fingerprint({"partitions": source, "code": source_code})
    tables = []
    result = {}
    with duckdb.connect(config={"threads": 2, "memory_limit": "800MB"}) as db:
        # Freeze all three sets of factors from daily files before reading any control-date minute prices.
        prepared = {d: prepare_daily(settings, db, reader, entries[d]) for d in DATES}
        for day in DATES:
            table, summary = evaluate(db, reader, day, prepared[day])
            tables.append(table)
            result[day] = summary
            print(day, json.dumps(summary, ensure_ascii=False), flush=True)
    if args.write:
        root = settings.reports / KIND / "factor_reconstruction" / TARGET / version
        root.mkdir(parents=True, exist_ok=True)
        details = root / "per_security.parquet"
        if not details.exists():
            parquet_new(pd.concat(tables, ignore_index=True), details)
        report = dict(
            version=version,
            partitions=source,
            code_sha256=source_code,
            details_sha256=sha256(details),
            results=result,
            target_vendor_rows_created=0,
        )
        manifest = root / "results.json"
        if not manifest.exists():
            json_new(manifest, report)
        elif json.loads(manifest.read_bytes()) != report:
            raise ValueError("existing study does not match verified results")
        explanation = root / "验证报告.md"
        body = report_text(result)
        if not explanation.exists():
            with explanation.open("x", encoding="utf8", newline="\n") as output:
                output.write(body)
        if explanation.read_text(encoding="utf8") != body:
            raise ValueError("factor trial report differs from the scored data")
        publish_note(settings, source, manifest, result)
        print("STUDY", manifest, flush=True)


if __name__ == "__main__":
    main()
