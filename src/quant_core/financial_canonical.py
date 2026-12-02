"""单层物化财务特征 Mart（`financial_canonical_v10`）。

将历史四层运行时补丁链（V9 -> profit_pilot -> annual_recovery -> target_recovery_v1）
无损物化为按月单文件不可变 Parquet，同时在 manifest 中完整保留上游 SHA-256 血缘；
读时一步直出，不改动也不删除任何历史 V9/补丁原始分区。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
import json
from typing import Any

import pandas as pd

from .config import PROJECT_ROOT, Settings, load_settings
from .data_api import read_pinned_parquet
from .lake import parquet_new
from .locking import exclusive_file_lock
from .market_factor_store import update_pointer, write_object
from .market_month import file_reference
from .published_experiments import PublicationReader

KIND = "financial_canonical_v10"


def _folder(settings: Settings):
    return settings.reports / KIND


def latest_release(settings: Settings | None = None) -> dict[str, Any] | None:
    """返回已物化的 canonical v10 发布清单；若尚未物化返回 None。"""
    resolved = load_settings() if settings is None else settings
    pointer = _folder(resolved) / "current.json"
    if not pointer.is_file():
        return None
    ref = json.loads(pointer.read_bytes())
    doc = PublicationReader(resolved).json(ref)
    if doc.get("kind") != KIND or not isinstance(doc.get("months"), dict):
        raise ValueError("financial_canonical_v10_manifest_invalid")
    return doc | {"release": ref}


def load_month(
    settings: Settings | None,
    month: str,
    *,
    price_volume_only: bool = False,
) -> pd.DataFrame:
    """直接读取单层物化后的月度财务特征 Parquet（O(1) 单文件读取）。"""
    resolved = load_settings() if settings is None else settings
    rel = latest_release(resolved)
    if rel is None:
        raise FileNotFoundError("financial_canonical_v10 尚未物化，请运行 scripts/materialize_financial_v10.py --write")
    if month not in rel["months"]:
        raise KeyError(f"financial_canonical_v10 中不包含月份 {month}")
    entry = rel["months"][month]
    path = PublicationReader(resolved).file(entry["data"])
    frame = read_pinned_parquet(path)
    if price_volume_only and "price_volume_valid" in frame.columns:
        frame = frame.loc[frame["price_volume_valid"].eq(True)].reset_index(drop=True)
    frame.attrs["dataset"] = KIND
    frame.attrs["month"] = month
    frame.attrs["source_sha256"] = entry["data"]["sha256"]
    return frame


def materialize(
    settings: Settings | None = None,
    *,
    months: Sequence[str] | None = None,
) -> dict[str, Any]:
    """从冻结的 target_recovery_v1 四层链逐月物化单层 Parquet 并原子更新发布指针。"""
    from . import target_recovery_panel

    resolved = load_settings() if settings is None else settings
    reader = PublicationReader(resolved)
    pin_path = PROJECT_ROOT / "config" / "target_recovery_release_v1.json"
    pin = json.loads(pin_path.read_bytes())
    panel_manifest = reader.json(pin["panel"])
    available_months = sorted(reader.json(panel_manifest["outputs"]["months"]))
    selected = list(available_months) if months is None else sorted(months)
    missing = set(selected) - set(available_months)
    if missing:
        raise ValueError(f"请求物化的月份超出 target_recovery_v1 范围: {sorted(missing)}")

    with exclusive_file_lock(resolved.state / (KIND + ".lock"), timeout=30.0):
        existing = latest_release(resolved)
        month_records: dict[str, Any] = dict(existing["months"]) if existing else {}
        reused = 0
        written = 0
        for month in selected:
            upstream_ref = reader.json(panel_manifest["outputs"]["months"])[month]
            if month in month_records and month_records[month].get("upstream_target_recovery") == upstream_ref:
                reused += 1
                continue
            frame = target_recovery_panel.load_month(resolved, month, price_volume_only=False)
            out_path = resolved.mart / KIND / month / (upstream_ref["sha256"][:16] + ".parquet")
            if not out_path.is_file():
                parquet_new(frame, out_path)
            data_ref = file_reference(resolved, out_path)
            month_records[month] = {
                "month": month,
                "rows": int(len(frame)),
                "columns": list(frame.columns),
                "data": data_ref,
                "upstream_target_recovery": upstream_ref,
            }
            written += 1

        release_doc = {
            "kind": KIND,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "upstream_release": pin["panel"],
            "months": dict(sorted(month_records.items())),
            "statistics": {
                "months": len(month_records),
                "written_this_run": written,
                "reused_this_run": reused,
                "total_rows": sum(int(item["rows"]) for item in month_records.values()),
            },
        }
        ref = write_object(resolved, _folder(resolved) / "releases", release_doc)
        update_pointer(_folder(resolved) / "current.json", ref)
        return release_doc | {"release": ref}
