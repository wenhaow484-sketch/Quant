"""最后一个历史月的到期报价复核。只追加独立评价表，不改原始标签、特征或任何指针。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from . import data_api
from .closing_monthly import HORIZONS
from .closing_update import closed_through
from .cross_month import has_window_event
from .datasets.daily import closing_dates
from .infra.artifacts import file_reference, json_new, utc_now
from .infra.config import within_root
from .infra.hashing import fingerprint, sha256
from .infra.parquet import parquet_new
from .infra.publication import PublicationReader
from .locking import exclusive_file_lock
from .market_factor_diagnostics import label_sources
from .mature_label_bridge_evidence import ZONE, local_windows, verify_windows
from .open_returns import IDENTITY_POLICY
from .reference_quality import check_keys

KIND = "mature_label_bridge_v1"
KEYS = ["stock_code", "trade_date", "security_id"]
PREFIX = "label_open_post_"
MISSING = "missing_selected_month_context"
OK = "ok_post_open_price_return"
RECOVERED = "verified_single_window_post_open"
AWAITING = "not_mature_at_cutoff"


def _implementation():
    return {
        p.name: sha256(p)
        for p in (
            Path(__file__),
            Path(__file__).with_name("mature_label_bridge_evidence.py"),
            Path(__file__).with_name("post_open_core.py"),
            Path(__file__).with_name("forward_inputs.py"),
            Path(__file__).with_name("cross_month.py"),
            Path(__file__).with_name("market_factor_diagnostics.py"),
            Path(__file__).with_name("datasets") / "daily.py",
        )
    }


LOADED_IMPLEMENTATION = _implementation()


def _validate_legacy(old, origin, days):
    check_keys(old, ["stock_code", "trade_date"])
    check_keys(old, ["security_id", "trade_date"])
    if (
        len(old) != len(origin)
        or not pd.MultiIndex.from_frame(old[KEYS]).isin(pd.MultiIndex.from_frame(origin[KEYS])).all()
        or not old.return_policy.eq(IDENTITY_POLICY).fillna(False).all()
    ):
        raise ValueError("旧标签与冻结的行情身份或契约不一致")
    aligned = origin.set_index(KEYS, verify_integrity=True).reindex(pd.MultiIndex.from_frame(old[KEYS]))
    for column in ("identity_warning", "is_st", "is_suspended", "entry_candidate"):
        source = aligned[column].reset_index(drop=True)
        previous = old[column].reset_index(drop=True)
        if not (source.eq(previous).fillna(False) | (source.isna() & previous.isna())).all():
            raise ValueError("信号日状态与冻结的候选池不一致")
    pos = days.get_indexer(old.trade_date)
    if (pos < 0).any() or pos.max() + 1 + max(HORIZONS) >= len(days):
        raise ValueError("日历未覆盖计划退出日")
    if not old[PREFIX + "entry_date"].eq(days[pos + 1]).all():
        raise ValueError("原始入场日偏离 T+1")
    for h in HORIZONS:
        key = str(h)
        end = old[PREFIX + "exit_date_" + key]
        expected_time = end.dt.tz_localize(ZONE) + pd.Timedelta(hours=15, minutes=1)
        if (
            not end.eq(days[pos + 1 + h]).all()
            or not old[PREFIX + "available_at_" + key].eq(expected_time).all()
        ):
            raise ValueError("原始收益日历或计划成熟时钟不符")
        valid = old[PREFIX + "valid_" + key]
        value = old[PREFIX + key]
        status = old[PREFIX + "status_" + key]
        if (
            status.isna().any()
            or valid.isna().any()
            or not valid.eq(status.eq(OK)).all()
            or not valid.eq(value.notna()).all()
            or not np.isfinite(value.loc[valid]).all()
        ):
            raise ValueError("原始收益、状态与有效标志不一致")


def _statistics(old_status, new_status):
    n = len(old_status)
    missing = old_status.eq(MISSING)
    added = new_status.eq(RECOVERED)
    valid = added | new_status.eq(OK)

    def ratio(count, total=n):
        return int(count) / int(total) if total else None

    return dict(
        rows=n,
        original_valid=int(old_status.eq(OK).sum()),
        original_context_missing=int(missing.sum()),
        added=int(added.sum()),
        added_fraction=ratio(added.sum()),
        context_recovered_fraction=ratio(added.sum(), missing.sum()),
        valid=int(valid.sum()),
        valid_fraction=ratio(valid.sum()),
        missing=int((~valid).sum()),
        missing_fraction=ratio((~valid).sum()),
        status={k: dict(rows=int(v), fraction=ratio(v)) for k, v in new_status.value_counts().items()},
    )


def _evaluate(old, daily, days, through, delisted, windows):
    """不读取预测分数、不根据收益筛选股票。使用市场日历的整段窗口而非个股下一次有报价日。"""
    origin = daily.loc[daily.trade_date.le(old.trade_date.max())]
    _validate_legacy(old, origin, days)
    check_keys(daily, ["stock_code", "trade_date"])
    check_keys(daily, ["security_id", "trade_date"])
    codes = pd.Index(sorted(old.stock_code.unique()))
    rows = codes.get_indexer(old.stock_code)
    pos = days.get_indexer(old.trade_date)
    start = pos + 1
    # 对每个真实交易代码保留整条市场日历。缺行、变码与复牌不能压缩收益窗口。
    grid = pd.MultiIndex.from_product([codes, days], names=["stock_code", "trade_date"])
    market = daily.set_index(["stock_code", "trade_date"]).reindex(grid)
    shape = (len(codes), len(days))

    def boolean(values):
        return values.fillna(False).to_numpy(bool).reshape(shape)

    member = boolean(market.security_id.notna())
    identity = boolean(market.identity_warning.fillna(True)).copy()
    identity_ids = market.security_id.fillna("").to_numpy().reshape(shape)
    identity[:, 1:] |= (identity_ids[:, 1:] != identity_ids[:, :-1]) & member[:, 1:] & member[:, :-1]
    suspended = boolean(market.is_suspended.eq(True))
    status_known = boolean(
        (market.is_suspended.eq(False) & market.trade_status_native.eq("0"))
        | (market.is_suspended.eq(True) & market.trade_status_native.eq("1"))
    )
    tradable = boolean(
        market.units_verified.eq(True) & np.isfinite(market.volume_shares) & market.volume_shares.gt(0)
    )
    opens = market.open_post.to_numpy(float).reshape(shape)
    retired = pd.to_datetime(old.stock_code.map(delisted))
    accepted, conflicts, receipts, proof_summary = verify_windows(daily, codes, days, HORIZONS, windows)
    output = old[KEYS + [PREFIX + "entry_date"]].copy()
    batches = {i: r["batch_id"] for i, r in enumerate(receipts)}
    arrivals = {r["batch_id"]: r["received_at"] for r in receipts}
    spans, before, after = {}, [], []
    for h in HORIZONS:
        key = str(h)
        value = old[PREFIX + key].copy()
        original = old[PREFIX + "status_" + key]
        end = start + h
        exit_day = old[PREFIX + "exit_date_" + key]
        candidate = original.eq(MISSING)
        if (candidate & exit_day.le(old.trade_date.max())).any():
            raise ValueError("旧缺口不属于跨月范围")
        reason = original.to_numpy(dtype=object, copy=True)

        def mark(mask, status):
            reason[np.asarray(mask, dtype=bool) & (reason == MISSING)] = status

        mark(exit_day.gt(through), AWAITING)
        mark(retired.notna() & retired.le(exit_day), "delisted_by_planned_exit")
        mark(has_window_event(~member, rows, start, end), "historical_membership_gap")
        mark(has_window_event(identity, rows, pos, end), "historical_identity_conflict")
        mark(has_window_event(~status_known, rows, start, end), "unknown_window_status")
        mark(suspended[rows, start], "entry_suspended")
        mark(suspended[rows, end], "planned_exit_suspended")
        mark(~tradable[rows, start] | ~tradable[rows, end], "unverified_endpoint_volume")
        buy, sell = opens[rows, start], opens[rows, end]
        with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            quoted = sell / buy - 1
        mark(
            ~np.isfinite(quoted) | (buy <= 0) | (sell <= 0) | ~np.isfinite(buy),
            "missing_or_invalid_open_post",
        )
        mark(has_window_event(conflicts, rows, start, end), "adjustment_conflict")
        proof = accepted[h][rows, start]
        mark(proof < 0, "unverified_open_post_bridge")
        recovered = reason == MISSING
        reason[recovered] = RECOVERED
        value.loc[recovered] = quoted[recovered]
        status = pd.Series(reason, index=old.index)
        if (
            not value.loc[~candidate].equals(old.loc[~candidate, PREFIX + key])
            or not status.loc[~candidate].eq(original.loc[~candidate]).all()
            or not value.notna().eq(status.isin([OK, RECOVERED])).all()
            or (value.notna() & exit_day.gt(through)).any()
        ):
            raise ValueError("衔接改变已冻结结果，或出现未到期报价")
        output[PREFIX + key] = value
        output[PREFIX + "valid_" + key] = value.notna()
        output[PREFIX + "status_" + key] = status
        output[PREFIX + "exit_date_" + key] = exit_day
        output[PREFIX + "available_at_" + key] = old[PREFIX + "available_at_" + key]
        output["original_status_" + key] = original
        witness = pd.Series(proof, index=old.index).where(recovered).map(batches).astype("string")
        output["witness_batch_" + key] = witness
        output["witness_received_at_" + key] = pd.to_datetime(witness.map(arrivals), utc=True, format="mixed")
        if not output["witness_received_at_" + key].notna().eq(recovered).all():
            raise ValueError("已补标签缺少独立批次或真实到件时钟")
        before.append(original)
        after.append(status)
        spans[key] = _statistics(original, status)
    output["research_ready"] = False
    output["evaluation_only"] = True
    output["executable_label_verified"] = False
    output["label_open_post_time_verified"] = False
    return (
        output,
        dict(
            horizons=spans,
            all_horizon_observations=_statistics(pd.concat(before), pd.concat(after)),
            evidence=proof_summary,
        ),
        receipts,
    )


def _sources(reader, market, close, month, through, old, calendar):
    base = market["months"][month]["source"]
    core = reader.json(base["base_core"]["quality"])
    selected = reader.json(base["open_selection"])
    quality = reader.json(selected["quality"])
    if (
        selected["base_core"] != base["base_core"]
        or quality["base_core"] != base["base_core"]
        or not quality["structural_pass"]
        or not quality["financial_pass"]
    ):
        raise ValueError("旧版开盘报价 Core 未通过核验")
    retired = {r["stock_code"]: r["known_delisting_date"] for r in core["known_later_delisted_coverage"]}
    excluded = set(old.origin_post_raw_batch_id.dropna())
    excluded.update(r["record"]["batch_id"] for r in quality["raw_references"])
    for day, item in close["days"].items():
        if day <= min(through, str(calendar[-1].date())):
            source = reader.json(item["source"])
            if source["trade_date"] != day or item["summary"]["retry_pending"]:
                raise ValueError("盘后日线未通过当日验收")
            excluded.update(r["batch_id"] for r in source["quotes"]["raw_receipts"])
    boundary = calendar[calendar > old.trade_date.max()][0]
    windows = local_windows(
        reader.settings,
        reader,
        boundary=boundary,
        last_exit=calendar[-1],
        through=through,
        excluded=excluded,
        minimum_horizon=min(HORIZONS),
    )
    return retired, windows


def mature_label_bridge(settings, *, through, month="2026-10"):
    """按查询日收盘计算独立历史评价。到件和派生时间不回填为原计划成熟时刻。"""
    through = date.fromisoformat(through).isoformat()
    snapshot = data_api.freeze_snapshot(settings, domains=("daily",))
    pins = snapshot["datasets"]["daily"]
    reader = PublicationReader(settings)
    market = reader.json(pins["market"])
    close = reader.json(pins["closing"])
    period = pd.Period(month, freq="M")
    start = str((period + 1).start_time.date())
    if (
        month != max(market["months"])
        or close["tracking_from"] != start
        or through > close["as_of"]
        or through < market["months"][month]["calendar"][-1]
    ):
        raise ValueError("须为旧行情最后一月，截止日须在该月末次收盘至已发布日之间")
    prior = label_sources(reader, [month], market["sources"])[month]
    if any(prior[k] != market["months"][month]["source"][k] for k in ("base_core", "open_selection")):
        raise ValueError("行情和原始标签来源不同")
    old = data_api.read_pinned_parquet(reader.file(prior["data"]))
    history = market["months"][month]["calendar"]
    if sorted(old.trade_date.dt.strftime("%Y-%m-%d").unique()) != history:
        raise ValueError("旧标签交易日与历史月日历不一致")
    following = closing_dates(settings, close, start, start[:4] + "-12-31")
    if not following or len(following) <= max(HORIZONS):
        raise ValueError("缺少独立的交易所日历")
    calendar = pd.DatetimeIndex(history + following[: max(HORIZONS) + 1])
    if not calendar.is_monotonic_increasing or not calendar.is_unique:
        raise ValueError("行情与盘后日历断裂")
    if date.fromisoformat(through) > closed_through(pd.Timestamp.now(tz=ZONE)):
        raise ValueError("截止日期尚未收盘")
    daily = data_api.read_daily(
        settings,
        day_from=month + "-01",
        day_to=min(through, str(calendar[-1].date())),
        snapshot=snapshot,
        strict=True,
    )
    retired, windows = _sources(reader, market, close, month, through, old, calendar)
    result, summary, receipts = _evaluate(old, daily, calendar, through, retired, windows)
    implementation = _implementation()
    if implementation != LOADED_IMPLEMENTATION:
        raise ValueError("核验过程中实现发生变化")
    inputs = dict(
        snapshot=snapshot,
        original=prior,
        calendar=calendar.strftime("%Y-%m-%d").tolist(),
        witnesses=receipts,
        implementation=implementation,
    )
    version = fingerprint(dict(kind=KIND, through=through, month=month, inputs=inputs))
    report = dict(
        kind=KIND,
        version=version,
        month=month,
        through=through,
        rows=len(result),
        research_ready=False,
        evaluation_only=True,
        prospective=False,
        executable_label_verified=False,
        policy=IDENTITY_POLICY,
        inputs=inputs,
        **summary,
        limitations=[
            "收益仅用于历史报价评价。按交易所日历取 T+1 至 T+1+h 开盘，不推断成交、费用或现金分红。",
            "计划到期日 15:01 是估计时钟，独立批次实际收到时间见凭证，派生时间见发布清单。",
            "原有值和其他缺因不动。只补单一独立批次逐日覆盖且开收盘尺度一致的缺上下文标签。",
        ],
    )
    result.attrs.update(kind=KIND, version=version, evaluation_only=True, research_ready=False)
    return result, report


def _readback(reader, ref, expected):
    actual = data_api.read_pinned_parquet(reader.file(ref))
    if list(actual.columns) != list(expected.columns) or len(actual) != len(expected):
        raise ValueError("只读回验的标签行列不一致")
    for key in expected.columns:
        left, right = actual[key], expected[key]
        if not (left.eq(right).fillna(False) | (left.isna() & right.isna())).all():
            raise ValueError(f"标签写入后逐值回验失败 {key}")


def _save(settings, result, report):
    """独立版本目录先验读分区，再排他创建清单。中断不留下可被当作正式发布的指针。"""
    version = report["version"]
    folder = within_root(settings.mart, f"{KIND}/{version}")
    manifest, data = folder / "manifest.json", folder / "labels.parquet"
    reader = PublicationReader(settings)
    with exclusive_file_lock(settings.state / (KIND + ".lock"), timeout=30.0):
        if data_api.freeze_snapshot(settings, domains=("daily",)) != report["inputs"]["snapshot"]:
            raise ValueError("生成期间日线已更新，须重新核验")
        if manifest.exists():
            reference = file_reference(settings, manifest)
            saved = reader.json(reference)
            if (
                saved.get("kind") != KIND
                or saved.get("research_ready") is not False
                or saved.get("evaluation_only") is not True
                or saved["audit"] != report
                or saved["data"]["path"] != data.relative_to(settings.warehouse).as_posix()
            ):
                raise ValueError("派生版本已有不同内容，拒绝替换")
            _readback(reader, saved["data"], result)
            return reference
        if not data.exists():
            parquet_new(result, data)
        data_ref = file_reference(settings, data)
        _readback(reader, data_ref, result)
        body = dict(
            kind=KIND,
            audit=report,
            data=data_ref,
            published_at=utc_now(),
            research_ready=False,
            evaluation_only=True,
        )
        json_new(manifest, body)
        reference = file_reference(settings, manifest)
        if reader.json(reference) != body:
            raise ValueError("派生清单回验失败")
        return reference


def run_mature_label_bridge(settings, *, through, month="2026-10", write=False):
    """默认仅返回汇总。显式写入只创建独立不可变评价表，不切换任何正式指针。"""
    result, report = mature_label_bridge(settings, through=through, month=month)
    release = _save(settings, result, report) if write is True else None
    summary = {k: v for k, v in report.items() if k != "inputs"}
    original = report["inputs"]["original"]
    return summary | dict(
        snapshot_sha256=report["inputs"]["snapshot"]["sha256"],
        original_sha256=original["data"]["sha256"],
        release=release,
    )
