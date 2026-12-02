"""Verify normal catalog queries against original PandaData bars and report every iFinD decision."""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
from urllib.parse import urlencode

import duckdb
import numpy as np
import pandas as pd

from ifind_data import scope
from quant_core.config import load_settings
from quant_core.lake import sha256
from quant_core.market_factor_store import write_object
from quant_core.minute_catalog import connect, partitions
from quant_core.minute_job import START, END, job_folder
from quant_core.minute_opening import raw_stocks
from quant_core.minute_preferred import PREFERRED, QUOTE_FIELDS, quote_tables
from quant_core.minute_source import KIND
from quant_core.published_experiments import PublicationReader


LABELS = {
    "traded_minute_prices": "有成交分钟的四价",
    "ifind_minutes_vs_daily_ohlc": "iFinD 分钟汇总与其日线四价",
    "minute_amount": "分钟成交额",
    "daily_amount": "全天成交额",
    "minute_activity": "分钟是否有成交",
    "minute_volume": "分钟成交量",
}
BASIS = {
    "exact": "逐分钟金额相同",
    "cumulative_nearest_yuan": "累计额四舍五入至元",
    "cumulative_truncated_yuan": "累计额截取整数元",
    "snapshot_cumulative_within_half_yuan": "240 个时点的累计成交股数与秒级快照相同，累计成交额每点相差至多半元，日终金额相同",
    "ifind_native": "四价、量额采用 iFinD。逐分钟成交笔数保留 PandaData 原值，标出成交量跨分钟的时点。",
}
PRICE_LABELS = {"open": "开", "high": "高", "low": "低", "close": "收"}


def validate(settings):
    reader = PublicationReader(settings)
    root = settings.reports / KIND / "opening_review" / "ifind"
    release_ref = json.loads((root / "current.json").read_bytes())
    release = reader.json(release_ref)
    comparison = reader.json(release["comparison"])
    audit, _ = scope(settings)
    if comparison["audit"] != audit:
        raise ValueError("different_audit_scope")
    original = reader.json(audit)
    versions = {d["day"]: d for d in partitions(settings, START, END)}
    changed = {d["day"] for d in original["days"] if versions[d["day"]]["ref"] != d["parent"]}
    if changed != set(release["partitions"]):
        raise ValueError("unexpected_original_snapshot_change")
    statuses = Counter()
    job = job_folder(settings, START, END, 512)
    with duckdb.connect(config={"threads": 2}) as db:
        for g in comparison["days"]:
            day = g["day"]
            records = {r["stock_code"]: r for r in g["records"]}
            codes = sorted(records)
            accepted = {c for c in codes if not records[c]["reasons"]}
            current = versions[day]
            if current["ref"] != release["partitions"].get(day, g["parent"]):
                raise ValueError("day_index_out_of_date")
            if json.loads((job / "days" / (day + ".json")).read_bytes())["publication"] != current["ref"]:
                raise ValueError("job_checkpoint_out_of_date")
            base = reader.json(g["parent"])
            live = reader.json(current["ref"])
            raw = raw_stocks(db, reader, base, "plain", accepted) if accepted else {}
            preferred = {c for c in accepted if records[c].get("quote_source") == "iFinD"}
            quotes = quote_tables(reader, g) if preferred else {}
            if sorted(live["inputs"].get("opening_review", {}).get("codes", [])) != sorted(accepted):
                raise ValueError("unexpected_formal_membership")
            if set(live["inputs"].get("opening_review", {}).get("preferred_codes", [])) != preferred:
                raise ValueError("unexpected_mixed_source_membership")
            with connect(settings, read_only=True) as catalog:
                where = " where trade_date=? and stock_code=any(?)"
                bars = catalog.execute(
                    "select * from minute_plain" + where + " order by stock_code,bar_time", [day, codes]
                ).df()
                cov = (
                    catalog.execute(
                        "select * from minute_coverage" + where + " and adjustment='plain'", [day, codes]
                    )
                    .df()
                    .set_index("stock_code")
                )
            by_code = dict(tuple(bars.groupby("stock_code")))
            if set(by_code) != accepted or set(cov.index) != set(codes) or not cov.index.is_unique:
                raise ValueError("catalog_has_incorrect_keys")
            for code, r in records.items():
                q = cov.loc[code]
                if q.version != current["version"] or q.security_id != r["security_id"]:
                    raise ValueError("wrong_formal_version_or_identity")
                if r["reasons"]:
                    if q.status != "daily_price_difference":
                        raise ValueError("disagreement_was_promoted")
                    statuses["held"] += 1
                    continue
                receipt, source = raw[code]
                saved = by_code[code].reset_index(drop=True)
                expected = source
                if code in preferred:
                    table = quotes[code]
                    if (list(saved.bar_time.dt.strftime("%Y-%m-%d %H:%M")) != table["time"]
                            or not saved.quote_source.eq("iFinD").all()
                            or not saved.num_trades_source.eq("PandaData").all()):
                        raise ValueError("mixed_minute_source_or_time_mismatch")
                    expected = source.copy()
                    expected[QUOTE_FIELDS] = pd.DataFrame(table["table"])[QUOTE_FIELDS].to_numpy()
                    shifted = expected.volume.to_numpy() != source.volume.to_numpy()
                    if not np.array_equal(saved.num_trades_timing_diff, shifted):
                        raise ValueError("wrong_per_minute_allocation_flags")
                    statuses["source_preference"] += 1
                    statuses["source_preference_bars"] += len(saved)
                    statuses["timing_difference_minutes"] += int(shifted.sum())
                    statuses["source_preference_trades"] += int(saved.num_trades.sum())
                first = int(np.flatnonzero(expected.volume.gt(0))[0])
                if (
                    q.status != "accepted"
                    or q.opening_check != (PREFERRED if code in preferred else "first_traded_minute")
                    or receipt != r["raw"]
                    or set(saved.version) != {current["version"]}
                    or len(saved) != 240
                    or saved.bar_time.nunique() != 240
                    or not np.array_equal(
                        saved.bar_time.to_numpy(), pd.to_datetime(source.datetime).to_numpy()
                    )
                    or q.first_traded_at != pd.Timestamp(expected.datetime.iloc[first])
                    or q.leading_empty_minutes != first
                    or q.ifind_amount_basis != r["amount_basis"]
                    or q.ifind_daily_trades != saved.num_trades.sum()
                    or q.ifind_daily_trades != r["ifind_daily_trades"]
                ):
                    raise ValueError("formal_minute_coverage_mismatch:" + day + ":" + code)
                fields = {
                    "open": "open",
                    "high": "high",
                    "low": "low",
                    "close": "close",
                    "volume_native": "volume",
                    "volume_shares": "volume",
                    "amount_native": "amount",
                    "amount_cny": "amount",
                    "num_trades": "num_trades",
                }
                if any(not np.array_equal(saved[target], expected[field]) for target, field in fields.items()):
                    raise ValueError("formal_vendor_value_mismatch:" + day + ":" + code)
                statuses["accepted"] += 1
                statuses["bars"] += len(saved)
    if (
        statuses["accepted"] != comparison["statistics"]["passed"]
        or statuses["held"] != comparison["statistics"]["held"]
    ):
        raise ValueError("formal_count_mismatch")
    return release_ref, release, comparison, dict(statuses)


def human_report(settings, release_ref, release, report, outcome):
    root = settings.reports / KIND / "opening_review" / "ifind"
    folder = root / "readback" / release_ref["sha256"]
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "核验与收录.md"
    evidence = write_object(
        settings, folder, dict(release=release_ref, counts=outcome, verifier_sha256=sha256(Path(__file__)))
    )
    local = lambda ref: Path(os.path.relpath(settings.warehouse / ref["path"], folder)).as_posix()
    columns = [
        "| 日期 | 股票 | 第一根有成交的分钟 | 全天成交笔数 | 核对结果 |",
        "| --- | --- | --- | ---: | --- |",
    ]
    held, passed = [], []
    for g in report["days"]:
        for r in g["records"]:
            code = r["stock_code"]
            link = "http://127.0.0.1:8501/?" + urlencode(
                dict(
                    page="数据质量",
                    view="minute",
                    minute_day=g["day"],
                    minute_adjustment="plain",
                    minute_symbol=code,
                )
            )
            if r["reasons"]:
                note = "、".join(LABELS.get(k, k) for k in r["reasons"])
                first = r.get("first_trade_price_difference")
                if first:
                    fields = "、".join(PRICE_LABELS[k] for k in first["fields"])
                    note += f"。首处成交价差异在 {first['time'][11:16]}（{fields}）。"
            else:
                note = BASIS[r["amount_basis"]]
                if r.get("dispute_decision") == "accepted_open_snapshot":
                    note = "首个成交分钟的四价得到秒级快照确认。" + note
            output = held if r["reasons"] else passed
            output.append(
                f"| {g['day']} | [{code}]({link}) | {r['first_traded_at'][11:16]} | {r['daily_trades']:,} | {note} |"
            )
    content = [
        "# iFinD 开盘复核与正式分钟线收录",
        "",
        f"核对 {len(held)+len(passed)} 个股票交易日。{len(passed)} 个已进入普通分钟正式表，共 {outcome['bars']:,} 根。另有 {len(held)} 个保留差异记录。",
        "",
        "以北京时间逐一对齐 240 个时点。逐分钟笔数取自 PandaData，全天合计与 iFinD 的日成交笔数核对。",
        *(["按指定来源收录的 " + str(outcome["source_preference"]) + " 项，全日四价与量额均来自 iFinD；"
           f"共 {outcome['timing_difference_minutes']} 个分钟标记了两家成交量分时差异。"
           "两份原件保留在各自的版本中。"] if outcome.get("source_preference") else []),
        "",
        "逐分钟金额优先按分比较。整数元记录与另一家分钟线逐点检验累计取整规则。另有完整秒级快照时，按相同分钟终点对齐累计股数和成交额，单列精度及日终核对结果。",
        "",
        f"[逐项比对结果]({local(release['comparison'])}) · [正式分区和版本]({local(release_ref)}) · [正式表读回记录]({local(evidence)})",
        "",
        "## 保留差异的股票交易日",
        "",
        *columns,
        *held,
        "",
        "## 已正式收录的股票交易日",
        "",
        *columns,
        *passed,
        "",
    ]
    text = "\n".join(content)
    if target.is_file():
        if target.read_text(encoding="utf-8") != text:
            raise ValueError("readback_report_content_changed")
    else:
        with target.open("x", encoding="utf-8", newline="\n") as output:
            output.write(text)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    settings = load_settings()
    results = validate(settings)
    print("LIVE_CATALOG", results[3], flush=True)
    if args.write:
        print("REPORT", human_report(settings, *results), flush=True)
