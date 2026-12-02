"""Sample-based comparison with original receipts, design weights and explicit denominators."""

import csv
from collections import Counter, defaultdict
from io import StringIO
import json
from math import sqrt
import os
from pathlib import Path
from statistics import variance
from tempfile import NamedTemporaryFile

import duckdb
import numpy as np
import pandas as pd

from ifind_compare import amount_basis, cents, day_tables
from ifind_data import COUNT, queries
from sample_sources import ENDPOINTS, batches, folder, opening_query, read_receipt, receipt_path
from quant_core.config import load_settings
from quant_core.lake import sha256
from quant_core.market_factor_store import update_pointer, write_object
from quant_core.minute_opening import raw_stocks, session, valid_clock
from quant_core.minute_source import PRICE
from quant_core.published_experiments import PublicationReader


METRICS = {
    "price_or_volume": "有成交时的四价或分钟股数有差异",
    "price": "有成交时开高低收至少一价不同",
    "volume": "分钟成交股数不同",
    "activity": "两家对该分钟是否有成交的记录不同",
    "cash_over": "该分钟成交额差超过 1 元",
    "material": "四价、股数或超过 1 元的金额差异",
    "cash_raw": "逐分比较原始成交额有差异",
    "empty_price": "两家均无成交时显示价不同",
}


def combine_opening(day, full, opening):
    """Combine only observed pre-09:31 turnover; require an identical 09:31 overlap."""
    if not full or not opening:
        return None, "缺少开盘短窗口", None
    cols = [*PRICE, "volume", "amount"]
    t = pd.DatetimeIndex(pd.to_datetime(opening["time"]))
    anchor = pd.Timestamp(day + " 09:31")
    if (
        not t.is_unique
        or len(t) < 2
        or not t.is_monotonic_increasing
        or t[-1] != anchor
        or t[0] < pd.Timestamp(day + " 09:25")
        or not set(cols) <= opening["table"].keys()
    ):
        return None, "缺少独立的开盘时间标签", None
    if full["thscode"] != opening["thscode"] or not set(cols) <= full["table"].keys():
        return None, "开盘窗口证券或字段不一致", None
    full_clock = pd.DatetimeIndex(pd.to_datetime(full["time"]))
    if list(full_clock).count(anchor) != 1:
        return None, "全天窗口缺少唯一的 09:31", None
    idx = full_clock.get_loc(anchor)
    sub = pd.DataFrame(opening["table"], index=t)[cols]
    full_row = [full["table"][k][idx] for k in cols]
    if not np.array_equal(
        np.asarray(full_row, dtype=float), sub.iloc[-1].to_numpy(dtype=float), equal_nan=True
    ):
        return None, "两次查询的 09:31 回包不一致", None
    if (
        not np.isfinite(sub[["volume", "amount"]]).all().all()
        or (sub[["volume", "amount"]] < 0).any().any()
        or (sub.volume != np.trunc(sub.volume)).any()
        or not sub.volume.gt(0).equals(sub.amount.gt(0))
    ):
        return None, "开盘成交量或金额无法核对", None
    active = sub[sub.volume > 0]
    if not np.isfinite(active[PRICE]).all().all() or (active[PRICE] <= 0).any().any():
        return None, "开盘有成交时价格缺失", None
    sums = {"volume": int(sub.volume.sum()), "amount": round(float(sub.amount.sum()), 2)}
    if len(active):
        sums.update(
            open=active.open.iloc[0],
            high=active.high.max(),
            low=active.low.min(),
            close=active.close.iloc[-1],
        )
    out = {k: list(v) for k, v in full["table"].items()}
    for k, v in sums.items():
        out[k][idx] = float(v)
    return full | {"table": out}, None, int(sub.volume.iloc[:-1].sum())


def compare_stock(day, code, raw, hf, count):
    grid = session(day)
    base = {"day": day, "stock_code": code, "exchange": code[-2:]}
    if raw is None or not valid_clock(raw, grid, code):
        return base | {"missing": "PandaData 普通分钟键不完整"}
    daily = (count or {}).get("table", {}).get(COUNT) or []
    reported = daily[0] if len(daily) == 1 else None
    if reported is not None and (not np.isfinite(reported) or reported < 0 or reported != int(reported)):
        reported = None
    base["daily_count_available"] = reported is not None
    base["daily_count_delta"] = None if reported is None else int(raw.num_trades.sum()) - int(reported)
    if not hf:
        return base | {"missing": "iFinD 无该证券的分钟记录"}
    clock = pd.DatetimeIndex(pd.to_datetime(hf["time"]))
    if len(clock) != 240 or not clock.is_unique or not clock.sort_values().equals(grid):
        return base | {"missing": "iFinD 分钟时间缺失或重复", "received_minutes": len(clock)}
    h = pd.DataFrame(hf["table"], index=clock).loc[grid].reset_index(drop=True)
    p = raw.reset_index(drop=True)
    if not set(PRICE + ["volume", "amount"]) <= set(h):
        return base | {"missing": "iFinD 缺少字段"}
    for f in (p, h):
        sizes = f[["volume", "amount"]].to_numpy(dtype=float)
        volume = sizes[:, 0]
        if not np.isfinite(sizes).all() or (sizes < 0).any() or (volume != np.trunc(volume)).any():
            return base | {"missing": "量额缺失或单位异常"}
        quoted = f.loc[f.volume.gt(0), PRICE].to_numpy(dtype=float)
        if not np.isfinite(quoted).all() or (quoted <= 0).any():
            return base | {"missing": "有成交的分钟四价不完整"}
    pp, hp = (f[PRICE].to_numpy(dtype=float) for f in (p, h))
    pv, hv = (f.volume.to_numpy(dtype="int64") for f in (p, h))
    try:
        pc, hc = cents(p.amount), cents(h.amount)
    except ValueError:
        return base | {"missing": "成交额无法精确到分"}
    active = (pv > 0) | (hv > 0)
    both = np.isfinite(pp) & np.isfinite(hp)
    price_diff = (both & (np.abs(pp - hp) > 1e-6)) | (np.isfinite(pp) != np.isfinite(hp))
    volume, cash = pv != hv, pc != hc
    prices = active & price_diff.any(axis=1)
    material_cash = abs(pc - hc) > 100
    basic = prices | volume
    flags = dict(
        price_or_volume=basic,
        price=prices,
        volume=volume,
        activity=(pv > 0) != (hv > 0),
        cash_over=material_cash,
        material=basic | material_cash,
        cash_raw=cash,
        empty_price=~active & price_diff.any(axis=1),
    )
    out = base | {k: int(v.sum()) for k, v in flags.items()}
    out.update(
        valid=True,
        active_minutes=int(active.sum()),
        amount_basis=amount_basis(p.amount, h.amount),
        day_volume_delta=int(pv.sum() - hv.sum()),
        day_amount_delta_cents=int(pc.sum() - hc.sum()),
        price_field_minutes={k: int((active & price_diff[:, j]).sum()) for j, k in enumerate(PRICE)},
        price_or_volume_times=grid[basic].strftime("%H:%M").tolist(),
        first_bar_volume_difference=int(pv[0] - hv[0]),
    )
    # Check whether unequal share totals rejoin on the following minute.
    cumulative = (pv - hv).cumsum()
    offset = np.flatnonzero(cumulative)
    out["all_volume_gaps_rejoin_next_minute"] = (
        bool(len(offset) and (offset < 239).all() and (cumulative[np.minimum(offset + 1, 239)] == 0).all())
        if volume.any()
        else None
    )
    which = np.flatnonzero(flags["material"])
    if len(which):
        i = int(which[0])
        out["first_difference"] = dict(
            time=grid[i].strftime("%H:%M"),
            fields=[k for k in ("price", "volume", "cash_over") if flags[k][i]],
            panda_volume=int(pv[i]),
            ifind_volume=int(hv[i]),
            panda_amount_cents=int(pc[i]),
            ifind_amount_cents=int(hc[i]),
        )
    return out


def estimates(rows, metric):
    valid = [r for r in rows if r.get("valid")]
    hit = sum(r[metric] > 0 for r in valid)
    bars = sum(r[metric] for r in valid)
    total_weight = sum(r["weight"] for r in valid)
    if not total_weight:
        return dict(days=0, minutes=0, day_rate=None, minute_rate=None, day_ci=None)
    rate = sum(r["weight"] * (r[metric] > 0) for r in valid) / total_weight
    minute_rate = sum(r["weight"] * r[metric] for r in valid) / (240 * total_weight)
    ci = None
    if rows[0]["group"] == "random" and 0 < hit < len(valid):
        strata = defaultdict(list)
        for r in rows:
            strata[(r["day"], r["exchange"])].append(r)
        var = 0.0
        for members in strata.values():
            n, population = len(members), members[0]["population"]
            residual = [float(r[metric] > 0) - rate if r.get("valid") else 0.0 for r in members]
            var += population**2 * (1 - n / population) * variance(residual) / n
        width = 1.96 * sqrt(var) / total_weight
        ci = [max(0, rate - width), min(1, rate + width)]
    return dict(days=hit, minutes=bars, day_rate=rate, minute_rate=minute_rate, day_ci=ci)


def summarize(rows):
    valid = [r for r in rows if r.get("valid")]
    counts = [r["daily_count_delta"] for r in rows if r.get("daily_count_available")]
    return dict(
        selected=len(rows),
        comparable=len(valid),
        minutes=240 * len(valid),
        stocks=len({r["stock_code"] for r in rows}),
        dates=len({r["day"] for r in rows}),
        missing=dict(Counter(r["missing"] for r in rows if not r.get("valid"))),
        metrics={k: estimates(rows, k) for k in METRICS},
        exact_amount_basis=dict(Counter(r["amount_basis"] for r in valid)),
        same_day_shares=sum(r["day_volume_delta"] == 0 for r in valid),
        day_cash_over_one=sum(abs(r["day_amount_delta_cents"]) > 100 for r in valid),
        day_cash_over_half=sum(abs(r["day_amount_delta_cents"]) > 50 for r in valid),
        all_volume_gaps_rejoin_next_minute=sum(
            r["all_volume_gaps_rejoin_next_minute"] is True for r in valid
        ),
        daily_count_checked=len(counts),
        daily_count_differences=sum(n != 0 for n in counts),
        active_minutes=sum(r["active_minutes"] for r in valid),
        first_bar_matched_shares=sum(r["first_bar_volume_difference"] == 0 for r in valid),
        most_frequent_difference_times=dict(
            Counter(t for r in valid for t in r["price_or_volume_times"]).most_common(8)
        ),
    )


def compare_plan(settings):
    reader = PublicationReader(settings)
    root = folder(settings)
    plan_ref = json.loads((root / "plan.json").read_bytes())
    plan = reader.json(plan_ref)
    historical = reader.json(plan["prior_comparison"])
    old = {g["day"]: g for g in historical["days"]}
    groups = {(g["day"], g["exchange"]): g for g in plan["strata"]}
    rows, inputs = [], {}
    with duckdb.connect(config={"threads": 2}) as db:
        for day, drawn in batches(plan).items():
            prior = old.get(day)
            previous = sorted(r["stock_code"] for r in prior["records"]) if prior else []
            if set(previous) & set(drawn):
                raise ValueError("overlapping_comparison_cohorts")
            base = reader.json(plan["manifests"][day])
            raw = raw_stocks(db, reader, base, "plain", set(drawn + previous))
            inputs[day] = {}
            for name, codes in (("random", drawn), ("opening", previous)):
                if not codes:
                    continue
                tables, refs = {}, {}
                for fn, body in queries(day, codes).items():
                    if fn not in ENDPOINTS:
                        continue
                    if name == "random":
                        ref, data = read_receipt(reader, receipt_path(settings, day, fn, body), fn, body)
                    else:
                        ref = prior["receipts"][fn]
                        rec = reader.json(ref)
                        if rec["endpoint"] != fn or rec["query"] != body or rec["result"]["errorcode"] != 0:
                            raise ValueError("wrong_earlier_comparison_inputs")
                        data = rec["result"]
                    refs[fn] = ref
                    tables[fn] = day_tables(data, set(codes))
                body = opening_query(day, codes)
                ref, data = read_receipt(
                    reader, receipt_path(settings, day, "high_frequency", body), "high_frequency", body
                )
                refs["opening_window"] = ref
                opening = day_tables(data, set(codes))
                inputs[day][name] = refs
                for code in codes:
                    receipt, frame = raw.get(code, (None, None))
                    full, count = tables["high_frequency"].get(code), tables["basic_data_service"].get(code)
                    same_label = compare_stock(day, code, frame, full, count)
                    aligned, missing, pre_volume = combine_opening(day, full, opening.get(code))
                    row = compare_stock(day, code, frame, aligned, count)
                    if missing:
                        row["missing"] = missing
                    g = groups[day, code[-2:]]
                    row.update(
                        group=name,
                        panda_receipt=receipt,
                        same_label=same_label,
                        pre_volume=pre_volume,
                        population=g["population"] if name == "random" else None,
                        weight=g["population"] / len(g["codes"]) if name == "random" else 1,
                    )
                    rows.append(row)
    samples = {k: [r for r in rows if r["group"] == k] for k in ("random", "opening")}
    if (
        len(samples["random"]) != sum(len(g["codes"]) for g in plan["strata"])
        or len(samples["opening"]) != plan["previous_stock_days"]
        or len({(r["day"], r["stock_code"]) for r in rows}) != len(rows)
    ):
        raise ValueError("sample_keys_missing_or_duplicated")
    by_market = {e: summarize([r for r in samples["random"] if r["exchange"] == e]) for e in ("SH", "SZ")}
    literal = {
        k: summarize([r | r["same_label"] | {"valid": r["same_label"].get("valid", False)} for r in v])
        for k, v in samples.items()
    }
    opening_diagnostics = {}
    for name, cohort in samples.items():
        comparable = [r for r in cohort if r.get("valid") and r["same_label"].get("valid")]
        opening_diagnostics[name] = dict(
            compared=len(comparable),
            positive_separate_opening=sum(r["pre_volume"] > 0 for r in comparable),
            first_volume_gap_exactly_explained=sum(
                r["same_label"]["first_bar_volume_difference"] == r["pre_volume"] for r in comparable
            ),
            solely_opening_price_or_volume=sum(
                r["same_label"]["price_or_volume"] > 0 and r["price_or_volume"] == 0 for r in comparable
            ),
        )
    return dict(
        plan=plan_ref,
        inputs=inputs,
        rows=rows,
        metrics=METRICS,
        opening=opening_diagnostics,
        population=sum(g["population"] for g in plan["strata"]),
        period=[min(plan["manifests"]), max(plan["manifests"])],
        summary={k: summarize(v) for k, v in samples.items()},
        same_label=literal,
        by_market=by_market,
        evaluator_sha256=sha256(Path(__file__)),
    )


def report_file(path, data):
    if path.exists():
        if path.read_bytes() != data:
            raise ValueError("sample_report_version_conflict")
        return
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


def save_report(settings, result):
    root = folder(settings)
    ref = write_object(settings, root / "results", result)
    target = root / "reports" / ref["sha256"]
    target.mkdir(parents=True, exist_ok=True)
    detail = target / "逐证券日.csv"
    fields = [
        "group",
        "day",
        "stock_code",
        "exchange",
        "population",
        "weight",
        "valid",
        "missing",
        *METRICS,
        "day_volume_delta",
        "day_amount_delta_cents",
        "daily_count_delta",
        "amount_basis",
        "pre_volume",
        "same_label_price_or_volume",
        "same_label_first_volume_delta",
    ]
    buffer = StringIO(newline="")
    w = csv.DictWriter(buffer, fields, extrasaction="ignore")
    w.writeheader()
    w.writerows(
        r
        | {
            "same_label_price_or_volume": r["same_label"].get("price_or_volume"),
            "same_label_first_volume_delta": r["same_label"].get("first_bar_volume_difference"),
        }
        for r in result["rows"]
    )
    report_file(detail, buffer.getvalue().encode("utf-8-sig"))
    sampled, old = (result["summary"][k] for k in ("random", "opening"))
    literal = result["same_label"]["random"]["metrics"]["price_or_volume"]
    opening = result["opening"]["random"]
    heading = [
        "# PandaData 与 iFinD 普通分钟线抽样对照",
        "",
        f"样本框覆盖 {result['period'][0]} 至 {result['period'][1]} 的 {sampled['dates']} 个交易日。排除原有 133 项后，"
        f"有 {result['population']:,} 个非停牌、完整且有成交的沪深证券日。每天在沪、深各按预先固定的随机排序抽取两项。"
        f"共抽 {sampled['selected']} 项，{sampled['comparable']} 项分钟数据可比，合计 {sampled['minutes']:,} 个分钟。",
        "",
        f"直接按时间标签比四价和股数，有 {literal['days']} 个证券日至少出现一处差异。iFinD 单列 09:30 的开盘记录。"
        f"补查短窗口后，{opening['first_volume_gap_exactly_explained']}/{opening['compared']} 项的首分钟股数差等于这条开盘记录的股数。"
        f"把 iFinD 开盘记录并入首根后，有 {opening['solely_opening_price_or_volume']} 个原有差异证券日的四价和股数完全对齐。"
        "下表使用对齐后的时间区间，两个供应商的正式行情均保留原值。",
        "",
        "| 差异口径 | 新样本有差异的证券日 | 按总体权重估计的证券日占比 | 新样本差异分钟 | 按总体权重估计的分钟占比 | 开盘异常组有差异的证券日 |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for k, label in METRICS.items():
        r = sampled["metrics"][k]
        o = old["metrics"][k]
        ci = r["day_ci"]
        band = f"（95% 区间 {ci[0]:.2%}–{ci[1]:.2%}）" if ci else ""
        heading.append(
            f"| {label} | {r['days']}/{sampled['comparable']} | {r['day_rate']:.2%}{band} | "
            f"{r['minutes']:,}/{sampled['minutes']:,} | {r['minute_rate']:.3%} | {o['days']}/{old['comparable']} |"
        )
    heading.extend(
        [
            "",
            "每个证券日只要有一分钟满足该行条件就计一次。四价在至少一方有成交时逐字段比较，"
            "容差为 0.000001 元，双方均无成交的显示价另列。股数逐股比较，原始成交额按分比较。"
            "金额差超过 1 元是本次抽样使用的阈值。各行可重叠。",
            "",
            "估计按各交易日、交易所的实际样本框大小加权。区间以股票交易日为抽样单位，使用分层不放回抽样方差和正态近似。"
            "分钟占比的分母含无成交分钟。原 133 项来自开盘异常筛查，单列计数。",
            "",
            f"新样本中沪市和深市各 {sampled['selected']//2} 项。开盘口径对齐后，沪市有 "
            f"{result['by_market']['SH']['metrics']['price_or_volume']['days']} 项、深市有 "
            f"{result['by_market']['SZ']['metrics']['price_or_volume']['days']} 项四价或股数出现差异。",
            "",
            f"逐分比较成交额有 {sampled['metrics']['cash_raw']['days']} 项出现过差异。其中 "
            f"{sum(sampled['exact_amount_basis'].get(k,0) for k in ('cumulative_nearest_yuan','cumulative_truncated_yuan'))} 项"
            "可以用同一取整规则重现全天每个分钟终点的累计成交额。",
            "",
            f"逐日核对后，{sampled['same_day_shares']}/{sampled['comparable']} 项的全天股数相等，"
            f"{sampled['day_cash_over_one']} 项全天成交额差超过 1 元。"
            f"另有 {sampled['daily_count_checked']} 项有 iFinD 日成交笔数，PandaData 分钟笔数加总后有 "
            f"{sampled['daily_count_differences']} 项与之不同。逐分钟笔数没有 iFinD 独立对照。",
            "",
            "[逐证券日明细](逐证券日.csv)",
        ]
    )
    doc = target / "抽样对照.md"
    body = "\n".join(heading) + "\n"
    report_file(doc, body.encode("utf8"))
    update_pointer(root / "current.json", ref)
    return doc


if __name__ == "__main__":
    cfg = load_settings()
    result = compare_plan(cfg)
    print(json.dumps(result["summary"], ensure_ascii=False), flush=True)
    print(save_report(cfg, result), flush=True)
