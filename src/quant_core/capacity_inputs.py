"""Immutable sources for reproducing an opening-auction capacity study."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
import pandas as pd

from .config import PROJECT_ROOT, Settings
from .data_api import read_financial
from .financial_canonical import latest_release
from .lab_data import LabInputs
from .lab_store import source_pins
from .lake import parquet_new, sha256
from .market_factor_store import current_market, write_object
from .opening_auction import releases
from .published_experiments import PublicationReader

KIND = "capacity_portfolio_study_v1"
FINANCE_COLUMNS = ["security_id", "trade_date", "vendor_log_market_cap",
                   "ordinary_book_to_vendor_market_cap", "parent_earnings_yield_ttm", "parent_roe_ttm"]


def pinned_inputs_ref(digest: str) -> dict[str, str]:
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("输入版本须为完整 SHA-256")
    return {"path": f"reports/{KIND}/inputs/{digest}.json", "sha256": digest}


def validate_frozen_inputs(bundle):
    months = bundle.get("months") or []
    if (bundle.get("kind") != "capacity_research_inputs_v1" or not months
            or set(bundle.get("finance", {})) != set(months)
            or set(bundle.get("labels", {})) != set(months)
            or any(not bundle["finance"][m].get("data") for m in months)):
        raise ValueError("冻结输入缺少逐月财务或标签版本")


def _freeze_finance(settings: Settings, frame: pd.DataFrame) -> dict[str, str]:
    folder = settings.reports / KIND / "finance"
    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder) as tmp:
        path = Path(tmp) / "values.parquet"
        digest = parquet_new(frame, path)["sha256"]
        destination = folder / (digest + ".parquet")
        if not destination.is_file():
            os.replace(path, destination)
        if sha256(destination) != digest:
            raise ValueError("财务输入快照校验失败")
    return {"path": destination.relative_to(settings.warehouse).as_posix(), "sha256": digest}


def capture_inputs(settings: Settings, start: str, end: str, *, persist: bool):
    if not all(re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", m) for m in (start, end)) or start > end:
        raise ValueError("容量研究月份无效")
    reader = PublicationReader(settings)
    market_ref, market = current_market(settings)
    lab = LabInputs(settings, source_pins())
    months = pd.period_range(start, end, freq="M").astype(str).tolist()
    if not market or not set(months) <= market["months"].keys() & lab.marts.keys():
        raise ValueError("指定月份缺行情或冻结标签")
    auction = releases(settings)
    available = {day: rec["ref"] for day, rec in sorted(auction.items()) if start <= day[:7] <= end}
    expected_days = {day for m in months for day in market["months"][m]["calendar"]}
    if expected_days != set(available):
        raise ValueError("竞价分区与研究交易日历不一致")
    labels = {m: reader.json(lab.marts[m])["partition"] for m in months}
    finance_pin = PROJECT_ROOT / "config" / "target_recovery_release_v1.json"
    raw_pin = finance_pin.read_bytes()
    release = json.loads(raw_pin)["panel"]
    reader.json(release)
    canonical = latest_release(settings)
    finance = {}
    for m in months:
        if canonical and m in canonical["months"]:
            finance[m] = {"source": canonical["release"], "data": canonical["months"][m]["data"]}
        elif persist:
            values = read_financial(settings, month=m, version="target_recovery_v1")
            if values.attrs.get("dataset") != "target_recovery_v1" or finance_pin.read_bytes() != raw_pin:
                raise ValueError("冻结过程中财务发布已切换，请重新固定输入")
            selected = values[FINANCE_COLUMNS].sort_values(["trade_date", "security_id"])
            finance[m] = {"source": release, "data": _freeze_finance(settings, selected)}
        else:
            finance[m] = {"source": release}
    bundle = {"kind": "capacity_research_inputs_v1", "months": months, "market": market_ref,
              "labels": labels, "finance": finance, "auction": available,
              "age_basis": "market_sessions_since_first_observed_verified_quote"}
    ref = write_object(settings, settings.reports / KIND / "inputs", bundle) if persist else None
    return bundle, ref


def study_code() -> tuple[dict[str, str], dict[str, str]]:
    names = ("capacity_portfolio.py", "capacity_inputs.py", "research_stats.py", "universe_rules.py",
             "research_dataset.py", "data_api.py")
    files = {name: Path(__file__).with_name(name).read_bytes() for name in names}
    return ({k: hashlib.sha256(v).hexdigest() for k, v in files.items()},
            {k: v.decode("utf-8") for k, v in files.items()})


def listing_evidence(reader, market, end):
    """A dated valid quote proves an identity was listed by that session, even across halts."""
    history = [item for m, item in sorted(market["months"].items()) if m <= end]
    dates = pd.Index(sorted({d for item in history for d in item["calendar"]}))
    paths = [str(reader.file(item["data"])) for item in history]
    with duckdb.connect() as db:
        first = db.execute("""
            SELECT security_id, min(trade_date)::VARCHAR AS first_day
            FROM read_parquet(?, hive_partitioning=false)
            WHERE NOT identity_warning AND units_verified AND (open > 0 OR close > 0)
            GROUP BY security_id
        """, [paths]).df().set_index("security_id")["first_day"].str[:10]
    return dates, first


def listed_sessions(frame, calendar, first_day):
    observed = frame["security_id"].map(first_day)
    start = calendar.get_indexer(observed)
    today = calendar.get_indexer(frame["trade_date"])
    age = pd.Series(today - start + 1, index=frame.index, dtype="Int32")
    return age.where((start >= 0) & (today >= start))
