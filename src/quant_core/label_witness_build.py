"""后到的复权报价只生成独立评价表。旧值、旧缺因、差额、见证批次和两个实际时钟并存。"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from . import data_api, mature_label_bridge as old
from .cross_month import has_window_event
from .infra.artifacts import file_reference, json_new, utc_now
from .infra.config import within_root
from .infra.hashing import fingerprint, sha256
from .infra.parquet import parquet_new
from .infra.publication import PublicationReader
from .label_witness import BASE, FIELDS, KIND, TARGET, cached_windows, isolated, scope
from .label_witness_fetch import attempts, pending_summary
from .lake import Lake
from .mature_label_bridge_evidence import _paired_prices
from .reference_quality import check_keys

ADDED = "verified_late_single_batch"
CONFLICT = "late_witness_price_conflict"


def _implementation():
    return {
        name: sha256(Path(__file__).with_name(name))
        for name in ("label_witness.py", "label_witness_fetch.py", "label_witness_build.py")
    }


LOADED = _implementation()


def _count(frame, h):
    k = str(h)
    status = frame["status_" + k]
    present = frame["return_" + k].notna()
    n = len(frame)
    return dict(
        rows=n,
        prior_valid=int(frame["prior_return_" + k].notna().sum()),
        target=int(frame["prior_status_" + k].eq(TARGET).sum()),
        added=int(status.eq(ADDED).sum()),
        isolated=int(status.eq(CONFLICT).sum()),
        valid=int(present.sum()),
        missing=int((~present).sum()),
        missing_fraction=float((~present).mean()),
        reasons={name: dict(rows=int(v), fraction=int(v) / n) for name, v in status.value_counts().items()},
    )


def _compare(prior, candidate, daily, days, windows, requests):
    """逐段验证交易日，不跨批、不挪动停牌日。新证据冲突影响独立版，不修改旧版。"""
    if not prior[old.KEYS].equals(candidate[old.KEYS]):
        raise ValueError("原标签与新评价身份、日期或顺序不一致")
    raws = []
    by_code = {}
    for key, (quotes, meta) in windows.items():
        for code in requests[key]["symbol"]:
            if code in by_code:
                raise ValueError("同一代码不能跨批")
            by_code[code] = meta
        if not quotes.empty:
            if not quotes.stock_code.isin(requests[key]["symbol"]).all():
                raise ValueError("见证代码不属于该批次")
            raws.append(quotes)
    raw = (
        pd.concat(raws, ignore_index=True)
        if raws
        else pd.DataFrame(columns=["stock_code", "trade_date", *FIELDS])
    )
    keys = ["stock_code", "trade_date"]
    check_keys(raw, keys)
    codes = pd.Index(sorted(prior.stock_code.unique()))
    index = pd.MultiIndex.from_product([codes, days], names=keys)
    market = daily.set_index(keys, verify_integrity=True).reindex(index)
    seen = index.isin(pd.MultiIndex.from_frame(raw[keys]))
    witness = raw.set_index(keys).reindex(index)
    shape = (len(codes), len(days))
    conflict = (
        seen & market.security_id.notna().to_numpy() & ~_paired_prices(market, witness, FIELDS)
    ).reshape(shape)
    prices = witness.open.to_numpy(float).reshape(shape)
    official = market.open_post.to_numpy(float).reshape(shape)
    rows = codes.get_indexer(prior.stock_code)
    entry = days.get_indexer(prior.label_open_post_entry_date)
    if (entry < 0).any():
        raise ValueError("入场日期无日历依据")
    out = prior[old.KEYS + ["label_open_post_entry_date"]].copy()
    for field in ("batch_id", "received_at"):
        out["witness_" + field] = prior.stock_code.map({code: item[field] for code, item in by_code.items()})
    out["witness_received_at"] = pd.to_datetime(out.witness_received_at, utc=True, format="mixed")
    for h in old.HORIZONS:
        k = str(h)
        end = entry + h
        values = prior[old.PREFIX + k]
        status = prior[old.PREFIX + "status_" + k]
        new_status = candidate[old.PREFIX + "status_" + k]
        target = status.eq(TARGET)
        complete = ~has_window_event(~seen.reshape(shape), rows, entry, end)
        bad = has_window_event(conflict, rows, entry, end)
        with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            raw_return = prices[rows, end] / prices[rows, entry] - 1
            reference = official[rows, end] / official[rows, entry] - 1
        eligible = target & new_status.eq(old.RECOVERED) & complete & ~bad
        resolved = values.where(~eligible, candidate[old.PREFIX + k])
        revised = status.where(~target, new_status).where(~eligible, ADDED)
        # 旧的停牌/身份等其他缺因原封保留。原有值与新目标遇到冲突均隔离。
        isolate = bad & (target | values.notna())
        revised = revised.mask(isolate, CONFLICT)
        resolved = resolved.mask(isolate)
        if (
            (eligible & (out.witness_received_at.isna() | resolved.isna())).any()
            or (~eligible & ~isolate & ~((values.isna() & resolved.isna()) | values.eq(resolved))).any()
            or (target & ~eligible & resolved.notna()).any()
        ):
            raise ValueError("补证越出允许范围")
        out["exit_date_" + k] = prior[old.PREFIX + "exit_date_" + k]
        out["prior_scheduled_at_" + k] = prior[old.PREFIX + "available_at_" + k]
        out["prior_return_" + k] = values
        out["prior_status_" + k] = status
        out["full_witness_" + k] = complete
        out["witness_conflict_" + k] = bad
        # 原始见证差额只作审计。缺窗口或两端非正时不生成可误用的收益。
        pair = complete & (prices[rows, entry] > 0) & (prices[rows, end] > 0) & np.isfinite(raw_return)
        out["witness_minus_official_" + k] = np.where(
            pair & np.isfinite(reference), raw_return - reference, np.nan
        )
        out["return_" + k] = resolved
        out["status_" + k] = revised
        out["added_" + k] = eligible
    out["evaluation_only"] = True
    out["research_ready"] = False
    out["executable_label_verified"] = False
    return out


def _build(settings, saved, prior, plan, found):
    reader = PublicationReader(settings)
    source = saved["audit"]["inputs"]
    if old._implementation() != source["implementation"] or _implementation() != LOADED:
        raise ValueError("复核源码与原始评价或已加载版本不同")
    snapshot = source["snapshot"]
    calendar = pd.DatetimeIndex(source["calendar"])
    daily = data_api.read_daily(
        settings,
        day_from=str(calendar[0].date()),
        day_to=str(calendar[-1].date()),
        snapshot=snapshot,
        strict=True,
    )
    legacy = data_api.read_pinned_parquet(reader.file(source["original"]["data"]))
    core = reader.json(source["original"]["base_core"]["quality"])
    retired = {r["stock_code"]: r["known_delisting_date"] for r in core["known_later_delisted_coverage"]}
    candidate, checks, _ = old._evaluate(
        legacy, daily, calendar, saved["audit"]["through"], retired, found.values()
    )
    out = _compare(prior, candidate, daily, calendar, found, plan["requests"])
    horizons = {str(h): _count(out, h) for h in old.HORIZONS}
    totals = {
        k: sum(r[k] for r in horizons.values())
        for k in ("rows", "prior_valid", "target", "added", "isolated", "valid", "missing")
    }
    totals["missing_fraction"] = totals["missing"] / totals["rows"]
    if totals["prior_valid"] + totals["added"] - totals["valid"] > totals["isolated"]:
        raise ValueError("旧值退出缺乏隔离依据")
    inputs = dict(
        baseline=BASE, plan=plan, witnesses=[meta for _, meta in found.values()], implementation=LOADED
    )
    audit = dict(
        kind=KIND,
        version=fingerprint(inputs),
        rows=len(out),
        inputs=inputs,
        evidence=checks["evidence"],
        horizons=horizons,
        all_horizon_observations=totals,
        evaluation_only=True,
        research_ready=False,
        prospective=False,
        use="仅供后到证据的历史报价评价。真实可见时间不早于独立发布，禁止作为旧版信号、训练时点或成交凭据。",
    )
    return out, audit


def _publish(settings, frame, audit):
    reader = PublicationReader(settings)
    folder = within_root(settings.mart, f"{KIND}/{audit['version']}")
    data = folder / "labels.parquet"
    manifest = folder / "manifest.json"
    if manifest.exists():
        reference = file_reference(settings, manifest)
        doc = reader.json(reference)
        if (
            doc["audit"] != audit
            or doc["kind"] != KIND
            or doc["research_ready"] is not False
            or doc["evaluation_only"] is not True
            or doc["data"]["path"] != data.relative_to(settings.warehouse).as_posix()
        ):
            raise ValueError("已有独立评价版本不匹配")
        old._readback(reader, doc["data"], frame)
        return reference
    if not data.is_file():
        parquet_new(frame, data)
    data_ref = file_reference(settings, data)
    old._readback(reader, data_ref, frame)
    derived_at = utc_now()
    if pd.Timestamp(derived_at) <= frame.witness_received_at.max():
        raise ValueError("独立派生时钟不得早于真实回执")
    doc = dict(
        kind=KIND,
        audit=audit,
        data=data_ref,
        derived_at=derived_at,
        published_at=utc_now(),
        research_ready=False,
        evaluation_only=True,
    )
    json_new(manifest, doc)
    reference = file_reference(settings, manifest)
    if reader.json(reference) != doc:
        raise ValueError("发布清单回验失败")
    return reference


def build_witness(settings, *, write=False):
    saved, prior, plan = scope(settings)
    if write is True:
        with Lake(isolated(settings)) as lake, lake.writer():
            return _run(settings, saved, prior, plan, write=True)
    return _run(settings, saved, prior, plan, write=False)


def _run(settings, saved, prior, plan, *, write):
    found = cached_windows(settings, plan, saved["published_at"])
    records = attempts(settings, plan)
    summary = pending_summary(plan, found, records)
    if not summary["ready_for_build"]:
        return summary | dict(release=None, blocked="仍有未接收的见证请求")
    frame, audit = _build(settings, saved, prior, plan, found)
    release = _publish(settings, frame, audit) if write else None
    return summary | {k: v for k, v in audit.items() if k != "inputs"} | dict(release=release)
