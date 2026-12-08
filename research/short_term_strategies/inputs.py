"""Freeze the published daily records and the minute bars used by this experiment."""
from __future__ import annotations

import argparse
from datetime import date
import hashlib
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from quant_core import closing_update, data_api, minute_catalog, opening_auction
from quant_core.capacity_portfolio import latest_capacity_study
from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.lake import json_new, parquet_new, sha256
from quant_core.published_experiments import PublicationReader


FIRST, LAST = "2021-01-01", "2026-12-02"
CACHE = PROJECT_ROOT / ".tmp" / "short_term_study_inputs"
KEY = ["stock_code", "trade_date"]
FLAGS = ["entry_candidate", "is_st", "is_suspended", "identity_warning", "units_verified", "trade_status_native"]
PRICES = ["open", "close", "open_post", "close_post", "amount_cny"]
LIMITS = ["pre_close", "limit_up", "limit_down"]
AUCTION = ["auction_price", "auction_volume_shares", "auction_amount_cny"]
BAR_FIELDS = ["open", "high", "low", "close", "volume_shares", "amount_cny"]
TIMES = {"0931": 571, "0935": 575, "0937": 577, "1400": 840, "1445": 885, "1447": 887}
EXEC_TIMES = ("0937", "1447")


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def normalize_dates(frame):
    frame["trade_date"] = pd.to_datetime(frame.trade_date).dt.strftime("%Y-%m-%d")
    return frame


def read_auctions(reader, refs):
    groups = []
    for day, ref in refs.items():
        doc = reader.json(ref)
        df = data_api.read_pinned_parquet(reader.file(doc["data"]), columns=[*KEY, "security_id", "status", *AUCTION])
        normalize_dates(df)
        if doc["trade_date"] != day or not df.trade_date.eq(day).all() or len(df) != doc["expected"]:
            raise ValueError(f"竞价分区的日期或行数不符 {day}")
        df.loc[~df.status.isin(("traded", "no_trade")), AUCTION] = np.nan
        df.loc[~df.status.eq("traded"), "auction_price"] = np.nan
        groups.append(df.drop(columns="status"))
    return pd.concat(groups, ignore_index=True)


def read_minutes(reader, day, ref):
    doc = reader.json(ref)
    bars = data_api.read_pinned_parquet(reader.file(doc["files"]["plain"]),
                                        columns=["security_id", "bar_time", *BAR_FIELDS])
    stamps = bars.bar_time.to_numpy(dtype="datetime64[m]")
    if pd.isna(stamps).any() or not (stamps.astype("datetime64[D]") == np.datetime64(day)).all():
        raise ValueError(f"分钟时间戳与分区不符 {day}")
    clock = stamps.astype(np.int64) % 1440
    fields = []
    for name, minute in TIMES.items():
        bar = bars.loc[clock == minute].set_index("security_id", verify_integrity=True)
        good = bar.volume_shares.gt(0) & bar.amount_cny.gt(0) & bar.low.gt(0) & bar.high.ge(bar.low)
        vwap = bar.amount_cny / bar.volume_shares
        good &= vwap.between(bar.low - 0.005, bar.high + 0.005)
        if name in EXEC_TIMES:
            fields.append(pd.DataFrame({f"vwap{name}": vwap.where(good), f"high{name}": bar.high.where(good),
                                        f"shares{name}": bar.volume_shares.where(good)}))
        else:
            px = bar.open if name == "0931" else bar.close
            fields.append(px.where(good & px.between(bar.low, bar.high)).rename(f"px{name}"))
    return pd.concat(fields, axis=1).reset_index().assign(trade_date=day)


def historical_month(reader, item, finance):
    df = normalize_dates(data_api.read_pinned_parquet(reader.file(item["inputs"]),
                         columns=[*KEY, "security_id", *FLAGS, *PRICES, "post_chain"]))
    core = item["source"]["base_core"]
    parts = [p for p in reader.json(core["manifest"])["files"] if p["table"] == "daily_prices"]
    limits = pd.concat([data_api.read_pinned_parquet(reader.file({
        "path": (Path(core["root"]) / p["path"]).as_posix(), "sha256": p["sha256"]}),
        columns=[*KEY, *LIMITS]) for p in parts], ignore_index=True)
    df = df.merge(normalize_dates(limits), on=KEY, how="left", validate="one_to_one")
    size = normalize_dates(data_api.read_pinned_parquet(reader.file(finance),
                           columns=["security_id", "trade_date", "vendor_log_market_cap"]))
    return df.merge(size.rename(columns={"vendor_log_market_cap": "size"}), on=["security_id", "trade_date"],
                    how="left", validate="one_to_one")


def closing_month(reader, dates, ref, auctions):
    parts = [data_api.read_pinned_parquet(reader.file(ref[d]["data"]),
             columns=[*KEY, *FLAGS, *PRICES, *LIMITS, "market_cap_cny"]) for d in dates]
    df = normalize_dates(pd.concat(parts, ignore_index=True))
    df["size"] = np.log(df.pop("market_cap_cny").where(lambda x: x.gt(0)))
    # 盘后发布与历史月度发布没有统一的复权接缝证明。跨界的价格窗口留空。
    df["post_chain"] = "closing_update_since_november"
    return df.merge(auctions[[*KEY, "security_id"]], on=KEY, how="left", validate="one_to_one")


def prepare():
    settings = load_settings()
    reader = PublicationReader(settings)
    capacity = latest_capacity_study(settings)["inputs"]
    bundle = reader.json(capacity)
    market = reader.json(bundle["market"])
    closing = closing_update.latest(settings)
    auction_registry = opening_auction.releases(settings)
    minutes = {p["day"]: p["ref"] for p in minute_catalog.partitions(
        settings, date(2024, 10, 8), date.fromisoformat(LAST))}
    days = sorted({d for m in market["months"].values() for d in m["calendar"] if FIRST <= d <= LAST}
                  | {d for d in closing["dates"] if FIRST <= d <= LAST})
    version = sha256(Path(__file__))
    result = {"capacity": capacity, "market": bundle["market"], "closing": closing["release"],
              "code": version, "calendar": days, "months": {}}
    CACHE.mkdir(parents=True, exist_ok=True)
    for month in sorted({d[:7] for d in days}):
        dates = [d for d in days if d.startswith(month)]
        auction = {d: bundle["auction"].get(d) or auction_registry[d]["ref"] for d in dates}
        bars = {d: minutes[d] for d in dates if d in minutes}
        refs = {"daily": market["months"][month]["inputs"] if month in market["months"]
                else {d: closing["days"][d]["data"] for d in dates}, "auction": auction, "minutes": bars,
                "core": market["months"][month]["source"]["base_core"]["manifest"] if month in market["months"] else None,
                "size": bundle["finance"][month]["data"] if month in market["months"] else None}
        key = fingerprint([version, refs])
        table = CACHE / f"{month}-{key}.parquet"
        receipt = table.with_suffix(".json")
        if receipt.exists():
            rec = json.loads(receipt.read_text(encoding="utf-8"))
            if sha256(table) != rec["sha256"]:
                raise ValueError("缓存校验失败")
        else:
            auc = read_auctions(reader, auction)
            df = (historical_month(reader, market["months"][month], refs["size"])
                  if month in market["months"] else closing_month(reader, dates, closing["days"], auc))
            df = df.loc[~df.stock_code.str.startswith(("30", "688")) & df.security_id.notna()].copy()
            df = df.merge(auc, on=[*KEY, "security_id"], how="left", validate="one_to_one")
            if bars:
                minute_df = pd.concat([read_minutes(reader, d, r) for d, r in bars.items()], ignore_index=True)
                df = df.merge(minute_df, on=["security_id", "trade_date"], how="left", validate="one_to_one")
            if df.duplicated(["security_id", "trade_date"]).any() or set(df.trade_date) != set(dates):
                raise ValueError(f"日线身份或日历错误 {month}")
            if not table.exists():
                parquet_new(df.sort_values(["trade_date", "security_id"]), table)
            rec = {"file": table.name, "sha256": sha256(table), "rows": len(df), "sources": refs}
            json_new(receipt, rec)
        result["months"][month] = {"file": table.name, "sha256": rec["sha256"], "receipt": receipt.name}
        if month.endswith(("-06", "-12")):
            print(f"已固定至 {month}", flush=True)
    manifest = CACHE / (fingerprint(result) + ".json")
    if not manifest.exists():
        json_new(manifest, result)
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", required=True)
    parser.parse_args()
    print(prepare())
