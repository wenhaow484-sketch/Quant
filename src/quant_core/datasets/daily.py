"""Read historical, monthly and incremental days without silently changing the security universe."""

from __future__ import annotations

from datetime import date

import pandas as pd

from ..config import load_settings
from ..schemas import SCHEMAS
from ..infra.publication import PublicationReader
from ..infra.parquet import read_pinned_parquet
from .query import coverage, date_range, describe, securities
from .snapshots import resolve_domain

OUTPUT = list(SCHEMAS["daily"].column_map)
BASE_COLUMNS = OUTPUT[:-4]


def closing_release(settings, snapshot=None):
    from ..closing_update import latest

    if snapshot is None:
        return latest(settings)
    ref = resolve_domain(snapshot, "daily")["closing"]
    if not ref:
        return None
    body = PublicationReader(settings).json(ref)
    if body["kind"] != "closing_update_v1" or body["dates"] != sorted(body["days"]):
        raise ValueError("盘后发布清单不一致")
    return body | {"release": ref}


def daily_pins(settings):
    from ..closing_monthly import latest
    from ..market_factor_store import current_market

    close = closing_release(settings)
    # An incremental publication is bound to its own historical identity anchor.
    market = close.get("baseline") if close else None
    if market is None:
        market = current_market(settings)[0]
    return dict(market=market, closing=close["release"] if close else None, monthly=latest(settings))


def read_closing_day(settings=None, day=None, *, snapshot=None, research=False):
    """原样读取盘后发布。research=True 增补跨月身份、上市年龄和流动性。"""
    from ..closing_update import load_day

    settings = settings or load_settings()
    release = closing_release(settings, snapshot)
    if not release:
        raise FileNotFoundError("尚无已发布的盘后收盘数据")
    target = date.fromisoformat(day).isoformat() if day is not None else release["as_of"]
    if target not in release["days"]:
        raise KeyError(f"盘后发布中不包含交易日 {target}")
    if research:
        return read_research_panel(settings, day_from=target, day_to=target, snapshot=snapshot)
    frame = load_day(settings, target, release=release)
    return describe(
        frame,
        dataset=release["kind"],
        trade_date=target,
        release_sha256=release["release"]["sha256"],
        **coverage(target, target, [target], expected=[target]),
    )


def read_closing_range(settings=None, *, day_from, day_to, symbols=None, snapshot=None, strict=False):
    """仅取盘后原始列。跨历史边界请用 read_daily，避免隐式丢弃历史区间。"""
    from ..closing_update import load_day

    start, end = date_range(day_from, day_to)
    settings = settings or load_settings()
    release = closing_release(settings, snapshot)
    if not release:
        raise FileNotFoundError("尚无已发布的盘后收盘数据")
    if start < release.get("tracking_from", release["dates"][0]):
        raise ValueError("查询早于盘后增量起点，请用 read_daily 跨历史区间读取")
    days = [d for d in release["dates"] if start <= d <= end]
    wanted = securities(symbols)
    expected = closing_dates(settings, release, start, end)
    meta = coverage(start, end, days, expected=expected, strict=strict)
    frames = []
    for day in days:
        frame = load_day(settings, day, release=release)
        if wanted is not None:
            frame = frame.loc[frame.stock_code.isin(wanted)]
        frames.append(frame)
    data = (
        pd.concat(frames, ignore_index=True)
        if frames
        else pd.DataFrame(columns=list(SCHEMAS["closing_daily"].column_map))
    )
    return describe(data, dataset=release["kind"], release_sha256=release["release"]["sha256"], **meta)


def read_closing_month(settings=None, *, month, snapshot=None):
    from .. import closing_monthly

    settings = settings or load_settings()
    months = (
        closing_monthly.latest(settings) if snapshot is None else resolve_domain(snapshot, "daily")["monthly"]
    )
    entry = months[month]
    frame = read_pinned_parquet(PublicationReader(settings).file(entry["data"]))
    return describe(
        frame,
        dataset=closing_monthly.KIND,
        month=month,
        through=entry["through"],
        sha256=entry["data"]["sha256"],
        labels=entry["labels"],
        research_ready=False,
    )


def closing_dates(settings, release, start, end):
    """Use the actual exchange calendars embedded in the publication; never fetch a calendar."""
    from ..closing_update import _calendar

    if not release or start > end:
        return []
    reader = PublicationReader(settings)
    expected: list[str] = []
    for year in range(int(start[:4]), int(end[:4]) + 1):
        sample = next((v for k, v in release["days"].items() if k.startswith(str(year))), None)
        if not sample or "source" not in sample:
            return None
        ref = reader.json(sample["source"])["calendar"]
        if ref["params"]["start_date"] > f"{year}0101" or ref["params"]["end_date"] < f"{year}1231":
            return None
        sessions, _ = _calendar(settings, ref, year, False)
        expected.extend(d for d in sessions.strftime("%Y-%m-%d") if start <= d <= end)
    return expected


def _market(reader, pins):
    if not pins["market"]:
        raise FileNotFoundError("缺少历史行情发布，不能通过样本库替代")
    market = reader.json(pins["market"])
    if market["kind"] != "market_factor_history_v1" or not market["months"]:
        raise ValueError("历史行情清单无效")
    return market


def _valid_month(record, close, identity, days):
    if not record:
        return False
    inputs = record["inputs"]
    return (
        inputs["identity"] == identity
        and all(day in inputs["days"] for day in days)
        and all(close["days"].get(d, {}).get("data") == ref for d, ref in inputs["days"].items())
    )


def anchor_ids(reader, ref):
    anchor = read_pinned_parquet(
        reader.file(ref), columns=["trade_date", "security_id", "stock_code", "identity_warning"]
    )
    anchor = anchor.loc[anchor.trade_date.eq(anchor.trade_date.max())]
    return anchor.set_index("stock_code", verify_integrity=True)


def apply_identity(frame, anchor):
    frame = frame.copy()
    mapped = frame.stock_code.map(anchor.security_id)
    if "security_id" in frame:
        mismatch = mapped.notna() & (frame.security_id.isna() | frame.security_id.ne(mapped))
    else:
        frame["security_id"] = mapped.fillna(frame.stock_code)
        mismatch = False
    frame["identity_warning"] = (
        frame.identity_warning.fillna(True)
        | mismatch
        | frame.stock_code.map(anchor.identity_warning).eq(True)
        | frame.duplicated(["trade_date", "security_id"], keep=False)
    )
    return frame


def _slice(frame, days, code_set, source):
    frame = frame.copy()
    frame["trade_date"] = pd.to_datetime(frame.trade_date)
    observed = frame.trade_date.dt.strftime("%Y-%m-%d")
    frame = frame.loc[observed.isin(days)].copy()
    if (
        set(frame.trade_date.dt.strftime("%Y-%m-%d")) != set(days)
        or frame.duplicated(["stock_code", "trade_date"]).any()
        or frame.stock_code.isna().any()
    ):
        raise ValueError(f"{source} 日期或证券日键不符")
    if code_set is not None:
        frame = frame.loc[frame.stock_code.isin(code_set)].copy()
    frame["source_dataset"] = source
    return frame[OUTPUT]


def _sources(settings, snapshot):
    pins = resolve_domain(snapshot, "daily") if snapshot is not None else daily_pins(settings)
    reader = PublicationReader(settings)
    market = _market(reader, pins)
    close = reader.json(pins["closing"]) if pins["closing"] else None
    if close and (close.get("baseline") != pins["market"] or close["dates"] != sorted(close["days"])):
        raise ValueError("增量日线和历史身份锚点不一致")
    return reader, market, close, pins


def _read(settings, sources, start, end, wanted, strict):
    reader, market, close, pins = sources
    history = market["months"]
    first = min(history) + "-01"
    last = max(history)
    border = close["tracking_from"] if close else str((pd.Period(last, freq="M") + 1).start_time.date())
    missing_months = [
        str(m)
        for m in pd.period_range(
            start, min(end, str((pd.Timestamp(border) - pd.Timedelta(days=1)).date())), freq="M"
        )
        if str(m) not in history
    ]
    if strict and (start < first or missing_months):
        raise ValueError(f"历史日线无完整月份 {missing_months}")
    frames = []
    versions = {}
    days = []
    for m, record in sorted(history.items()):
        if not start[:7] <= m <= end[:7]:
            continue
        pick = [d for d in record["calendar"] if start <= d <= end and d < border]
        if not pick:
            continue
        path = reader.file(record["data"])
        frame = read_pinned_parquet(path, columns=OUTPUT[:-1])
        frames.append(_slice(frame, pick, wanted, "market_factor_history_v1"))
        versions[m] = record["data"]["sha256"]
        days.extend(pick)
    expected: list[str] | None = list(days)
    if end >= border:
        closing = closing_dates(settings, close, max(start, border), end) if close else None
        expected = days + closing if closing is not None else None
        trade_days = [d for d in (close or {}).get("dates", []) if max(start, border) <= d <= end]
        identity = history[last]["inputs"]
        anchor = anchor_ids(reader, identity) if trade_days else None
        for m in sorted({d[:7] for d in trade_days}):
            selected = [d for d in trade_days if d.startswith(m)]
            record = pins["monthly"].get(m)
            if _valid_month(record, close, identity, selected):
                groups = [(record["data"], selected, "closing_monthly_v1")]
            else:
                groups = [(close["days"][d]["data"], [d], "closing_update_v1") for d in selected]
            for ref, targets, kind in groups:
                # Never project a future return, exit day or post-decision label into a research input.
                cols = BASE_COLUMNS + (["security_id"] if kind == "closing_monthly_v1" else [])
                frame = apply_identity(read_pinned_parquet(reader.file(ref), columns=cols), anchor)
                frame["feature_available_at"] = pd.Timestamp(close["published_at"]).tz_convert(
                    "Asia/Shanghai"
                )
                frame["feature_time_verified"] = False
                frames.append(_slice(frame, targets, wanted, kind))
                versions[targets[0] if kind == "closing_update_v1" else m] = ref["sha256"]
            days.extend(selected)
    if len(set(days)) != len(days):
        raise ValueError("重复交易日分区")
    meta = coverage(start, end, days, expected=expected, strict=strict)
    if missing_months:
        meta.update(coverage_status="partial", missing_months=missing_months)
    result = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=OUTPUT)
    result = result.sort_values(["trade_date", "stock_code"], ignore_index=True)
    if result.duplicated(["trade_date", "stock_code"]).any():
        raise ValueError("重复股票日")
    return describe(
        result,
        dataset="daily",
        versions=versions,
        historical_release=pins["market"]["sha256"],
        closing_release=(pins["closing"] or {}).get("sha256"),
        research_ready=False,
        **meta,
    )


def read_daily(settings=None, *, day_from, day_to, symbols=None, snapshot=None, strict=True):
    """按交易所日历拼接历史、归档与增量的共同量价字段。默认拒绝部分数据。"""
    start, end = date_range(day_from, day_to)
    settings = settings or load_settings()
    return _read(settings, _sources(settings, snapshot), start, end, securities(symbols), strict)


def prepare_panel(frame, calendar, observed, config=None):
    """上市日为首次可靠报价的保守下界，交易额窗口必须覆盖连续 20 个有效交易日。"""
    import numpy as np
    from ..universe_rules import UniverseFilterConfig, eligible_universe

    result = frame.copy()
    sessions = pd.DatetimeIndex(calendar)
    if not sessions.is_unique or not sessions.is_monotonic_increasing:
        raise ValueError("交易日历重复或乱序")
    seq = pd.Series(sessions.get_indexer(pd.to_datetime(frame.trade_date)), index=frame.index)
    if seq.lt(0).any():
        raise ValueError("面板存在日历外行情")
    known = pd.to_datetime(frame.security_id.map(observed))
    start = sessions.get_indexer(known)
    result["listed_sessions"] = (seq - start + 1).where((start >= 0) & (seq >= start)).astype("Int32")
    valid = (
        frame.units_verified.eq(True)
        & frame.identity_warning.eq(False)
        & frame.is_suspended.eq(False)
        & frame.trade_status_native.astype(str).eq("0")
        & np.isfinite(frame.amount_cny)
        & frame.amount_cny.ge(0)
    )
    work = frame[["security_id", "trade_date"]].assign(seq=seq, amount=frame.amount_cny.where(valid))
    work = work.sort_values(["security_id", "trade_date"])
    by_id = work.groupby("security_id", sort=False)
    # Duplicate identities must invalidate a window, even if a gap cancels the extra row.
    contiguous = by_id.seq.diff().eq(1)
    consecutive = contiguous.groupby(work.security_id).rolling(19, min_periods=19).sum().droplevel(0)
    mean = by_id.amount.rolling(20, min_periods=20).mean().droplevel(0)
    result["avg_amount_20d_cny"] = mean.where(consecutive.eq(19)).reindex(result.index)
    cfg = config or UniverseFilterConfig(min_amount_quantile=0.05)
    result["eligible"] = eligible_universe(result, cfg)
    result.attrs["universe"] = vars(cfg)
    return result


def read_research_panel(settings=None, *, day_from, day_to, symbols=None, config=None, snapshot=None):
    """保留全池排除行。先在完整横截面计算流动性门槛，然后执行展示用证券过滤。"""
    settings = settings or load_settings()
    start, end = date_range(day_from, day_to)
    sources = _sources(settings, snapshot)
    reader, market, close, pins = sources
    previous = [
        d
        for m, rec in sorted(market["months"].items())
        for d in rec["calendar"]
        if d < start and (not close or d < close["tracking_from"])
    ]
    if close:
        previous.extend(d for d in close["dates"] if d < start)
    warmup = previous[-19] if len(previous) >= 19 else previous[0] if previous else start
    frame = _read(settings, sources, warmup, end, None, True)
    days = frame.attrs["published_days"]
    from .identity import listing_evidence

    clock, first = listing_evidence(reader, market, end[:7])
    clock = list(clock)
    extra = []
    if close:
        anchor = anchor_ids(reader, market["months"][max(market["months"])]["inputs"])
        for day in close["dates"]:
            if day > end:
                break
            ref = close["days"][day]["data"]
            cols = ["stock_code", "trade_date", "units_verified", "identity_warning", "open", "close"]
            part = apply_identity(read_pinned_parquet(reader.file(ref), columns=cols), anchor)
            extra.append(
                part.loc[
                    part.units_verified.eq(True)
                    & part.identity_warning.eq(False)
                    & (part.open.gt(0) | part.close.gt(0)),
                    ["security_id", "trade_date"],
                ]
            )
            clock.append(day)
        if extra:
            other = pd.concat(extra).groupby("security_id").trade_date.min().dt.strftime("%Y-%m-%d")
            first = pd.concat([first, other]).groupby(level=0).min()
    if not frame.empty:
        panel = prepare_panel(frame, clock, first, config)
    else:
        panel = frame.assign(
            listed_sessions=pd.Series(dtype="Int32"),
            avg_amount_20d_cny=pd.Series(dtype=float),
            eligible=pd.Series(dtype=bool),
        )
    keep = (
        panel.trade_date.between(pd.Timestamp(start), pd.Timestamp(end)) if not panel.empty else slice(None)
    )
    panel = panel.loc[keep].copy()
    wanted = securities(symbols)
    if wanted is not None:
        panel = panel.loc[panel.stock_code.isin(wanted)]
    return describe(
        panel.reset_index(drop=True),
        dataset="research_daily",
        age_basis="first_verified_quote",
        **coverage(start, end, [d for d in days if d >= start], expected=[d for d in days if d >= start]),
    )
