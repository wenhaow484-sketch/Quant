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
from .infra.parquet import read_pinned_parquet
from .infra.parquet import parquet_new
from .locking import exclusive_file_lock
from .infra.publication import update_pointer, write_object
from .infra.artifacts import file_reference
from .infra.publication import PublicationReader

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


def upstream(settings: Settings):
    """Read one immutable upstream index. Reject a withdrawn or inconsistent publication."""
    pin = json.loads((PROJECT_ROOT / "config/target_recovery_release_v1.json").read_bytes())
    if pin.get("published") is not True:
        raise ValueError("财务补缺版本未发布")
    reader = PublicationReader(settings)
    manifest = reader.json(pin["panel"])
    if "quality" in pin and reader.json(pin["quality"])["dependencies"]["panel"] != pin["panel"]:
        raise ValueError("财务核验与上游发布不一致")
    months = reader.json(manifest["outputs"]["months"])
    return pin["panel"], months


def validate_upstream(canonical, release, months):
    if canonical is None:
        return
    if (
        canonical.get("kind") != KIND
        or not canonical.get("months")
        or any(
            not isinstance(item, dict) or item.get("month") != key or item.get("verified_exact") is not True
            for key, item in canonical["months"].items()
        )
    ):
        raise ValueError("财务物化月份缺少逐值等价核验")
    if canonical.get("upstream_release") != release or any(
        key not in months or item.get("upstream_target_recovery") != months[key]
        for key, item in canonical["months"].items()
    ):
        raise ValueError("财务物化发布与上游月份不一致")


def checked_release(settings: Settings):
    result = latest_release(settings)
    if result:
        validate_upstream(result, *upstream(settings))
    return result


def read_entry(settings, month, release, *, price_volume_only=False):
    entry = release["months"][month]
    path = PublicationReader(settings).file(entry["data"])
    frame = read_pinned_parquet(path)
    if len(frame) != entry["rows"] or list(frame.columns) != entry["columns"] or entry["month"] != month:
        raise ValueError("财务物化记录与实际分区不一致")
    if price_volume_only:
        frame = frame.loc[frame["price_volume_valid"].eq(True)].reset_index(drop=True)
    frame.attrs.update(
        dataset=KIND,
        month=month,
        source_sha256=entry["data"]["sha256"],
        release_sha256=release["release"]["sha256"],
        upstream_sha256=release["upstream_release"]["sha256"],
    )
    return frame


def load_month(settings: Settings | None, month: str, *, price_volume_only: bool = False) -> pd.DataFrame:
    resolved = load_settings() if settings is None else settings
    rel = checked_release(resolved)
    if rel is None:
        raise FileNotFoundError("financial_canonical_v10 尚未物化")
    return read_entry(resolved, month, rel, price_volume_only=price_volume_only)


def verify_month(frame, stored, month):
    """Check every value including NULL, row order, signal month and complete identity keys."""
    keys = ["security_id", "trade_date"]
    if (
        frame.empty
        or frame[keys].isna().any().any()
        or frame.duplicated(keys).any()
        or not pd.to_datetime(frame.trade_date).dt.strftime("%Y-%m").eq(month).all()
    ):
        raise ValueError("财务面板键或月份不符")
    try:
        pd.testing.assert_frame_equal(
            frame.reset_index(drop=True), stored, check_exact=True, check_dtype=False
        )
    except AssertionError as error:
        raise ValueError("财务物化逐值校验失败") from error


def materialize(
    settings: Settings | None = None,
    *,
    months: Sequence[str] | None = None,
) -> dict[str, Any]:
    """从冻结的 target_recovery_v1 四层链逐月物化单层 Parquet 并原子更新发布指针。"""
    from . import target_recovery_panel

    resolved = load_settings() if settings is None else settings
    reader = PublicationReader(resolved)
    panel, month_index = upstream(resolved)
    available_months = sorted(month_index)
    selected = available_months if months is None else sorted(set(months))
    if not selected or set(selected) - set(available_months):
        raise ValueError("物化月份为空或超出 target_recovery_v1 范围")

    with exclusive_file_lock(resolved.state / (KIND + ".lock"), timeout=30.0):
        existing = latest_release(resolved)
        month_records: dict[str, Any] = {}
        if existing and existing["upstream_release"] == panel:
            month_records = {
                k: v
                for k, v in existing["months"].items()
                if k in month_index
                and v["upstream_target_recovery"] == month_index[k]
                and v.get("month") == k
                and v.get("verified_exact") is True
            }
        reused = written = 0
        for month in selected:
            upstream_ref = month_index[month]
            if month in month_records:
                reader.file(month_records[month]["data"])
                reused += 1
                continue
            frame = target_recovery_panel.load_month(resolved, month, price_volume_only=False)
            # A new parent must never inherit an old partial release or alias its data path.
            out_path = resolved.mart / KIND / month / panel["sha256"] / (upstream_ref["sha256"] + ".parquet")
            if not out_path.is_file():
                parquet_new(frame, out_path)
            data_ref = file_reference(resolved, out_path)
            verify_month(frame, read_pinned_parquet(reader.file(data_ref)), month)
            month_records[month] = {
                "month": month,
                "rows": len(frame),
                "columns": list(frame.columns),
                "data": data_ref,
                "upstream_target_recovery": upstream_ref,
                "verified_exact": True,
            }
            written += 1

        if (panel, month_index) != upstream(resolved):
            raise ValueError("物化期间上游财务版本已变更")
        if existing and not written and existing["months"] == month_records:
            return existing | {
                "statistics": existing["statistics"] | {"written_this_run": 0, "reused_this_run": reused}
            }
        release_doc = {
            "kind": KIND,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "upstream_release": panel,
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
