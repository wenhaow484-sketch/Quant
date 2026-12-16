"""逐股对照昨收与当日三份名单。缺席不推断为正常，新增代码不自动承接身份。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from . import premarket_clock as clock
from .datasets.daily import anchor_ids, apply_identity
from .forward_inputs import state_requests, validate_receipt_request
from .infra.parquet import read_pinned_parquet
from .lake import request_key
from .reference_quality import check_keys, read_raw
from .research_dataset import is_shsz_ashare

TRADE = "get_trade_list"
SUSPEND = "get_suspended_list"
ST = "get_st_list"
METHODS = (TRADE, SUSPEND, ST)


def requests_for(day):
    pairs = state_requests(pd.DatetimeIndex([day]))
    if tuple(m for m, _ in pairs) != METHODS:
        raise ValueError("unexpected_premarket_methods")
    compact = day.replace("-", "")
    for method, params in pairs:
        validate_receipt_request(method, params)
        expected = (
            dict(date=[compact], exchange="SH")
            if method == TRADE
            else dict(start_date=compact, end_date=compact)
        )
        if params != expected:
            raise ValueError("unexpected_premarket_scope")
    return [dict(method=m, params=p, key=request_key(m, p)) for m, p in pairs]


def _booleans(series):
    return series.map(lambda v: isinstance(v, (bool, np.bool_))).all()


def previous_roster(reader, refs, previous, target, now):
    checked = clock.market(reader.settings, previous, target, now, reader, refs)
    if not checked["gates"]["daily"]:
        raise ValueError("prior_daily_not_accepted")
    closed = reader.json(refs["daily"])
    reader.file(closed["days"][previous]["source"])
    market = reader.json(closed["baseline"])
    anchor_ref = market["months"][max(market["months"])]["inputs"]
    anchor = anchor_ids(reader, anchor_ref)
    frame = read_pinned_parquet(
        reader.file(checked["daily"]),
        columns=["trade_date", "stock_code", "identity_warning", "is_st", "is_suspended"],
    )
    check_keys(frame, ["stock_code"])
    if (
        len(frame) != checked["rows"]
        or not frame.trade_date.eq(pd.Timestamp(previous)).all()
        or not frame.stock_code.map(is_shsz_ashare).all()
        or not all(_booleans(frame[col]) for col in ("is_st", "is_suspended", "identity_warning"))
    ):
        raise ValueError("incorrect_previous_roster")
    frame = apply_identity(frame, anchor)
    # apply_identity 的代码兜底只用于展示。不能把未确认的身份当成历史可比身份。
    frame["identity_warning"] |= ~frame.stock_code.isin(anchor.index)
    frame.loc[frame.identity_warning, "security_id"] = None
    return frame, dict(checked=checked, identity_anchor=anchor_ref)


def read_receipt(reader, call, request, day):
    record = call["record"]
    frame, meta = read_raw(reader, record)
    if (
        meta["method"] != request["method"]
        or meta["params"] != request["params"]
        or record["method"] != request["method"]
        or meta["source"] != "pandadata"
        or record["batch_id"] != meta["batch_id"]
        or meta["request_key"] != request["key"]
        or record["request_key"] != request["key"]
        or record["fetched_at"] != meta["fetched_at"]
        or len(frame) != call["rows"]
        or meta["empty_response"] != frame.empty
        or meta["provider"]["scope"] != "premarket_state_v1"
        or meta["provider"]["attempt"] != call["marker"]
        or reader.json(call["marker"]) != dict(day=day, request=request, started_at=call["started_at"])
        or meta["provider"]["received_at"] != call["received_at"]
    ):
        raise ValueError("premarket_receipt_mismatch")
    start, end, stored = map(clock.local, (call["started_at"], call["received_at"], meta["fetched_at"]))
    if not (start.date().isoformat() == day and start <= end <= stored < clock.cutoff(day)):
        return None, "late_or_unordered"
    if frame.empty:
        return None, "empty"
    return validate_frame(request["method"], frame, day)


def validate_frame(method, frame, day):
    required = {TRADE: None, ST: "is_st", SUSPEND: "is_suspended"}[method]
    if (
        not {"date", "symbol"}.issubset(frame)
        or frame.columns.duplicated().any()
        or (required and required not in frame)
    ):
        return None, "invalid_schema"
    if not frame.date.astype(str).isin([day, day.replace("-", "")]).all():
        return None, "unexpected_session"
    if (
        not frame.symbol.astype("string").str.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", na=False).all()
        or frame.symbol.duplicated().any()
    ):
        return None, "invalid_or_duplicate_symbol"
    if required and not _booleans(frame[required]):
        return None, "invalid_boolean"
    local = frame.loc[frame.symbol.map(is_shsz_ashare)].set_index("symbol")
    if set(local.index.str[-2:]) != {"SH", "SZ"}:
        return None, "missing_exchange"
    return local, "observed"


def compare(previous, frames, day):
    trade, susp, st = (frames.get(m) for m in METHODS)
    prior = previous.set_index("stock_code", verify_integrity=True)
    codes = set(prior.index)
    for table in (trade, susp, st):
        if table is not None:
            codes.update(table.index)
    result = pd.DataFrame(index=pd.Index(sorted(codes), name="stock_code"))
    result["trade_date"] = pd.Timestamp(day)
    result["previous_security_id"] = prior.security_id
    result["in_previous"] = result.index.isin(prior.index)
    result["known_previous_id"] = result.previous_security_id.notna()
    result["in_trade_list"] = pd.array(
        result.index.isin(trade.index) if trade is not None else [None] * len(result), dtype="boolean"
    )
    for col, table in (("is_st", st), ("is_suspended", susp)):
        result["previous_" + col] = prior[col].reindex(result.index).astype("boolean")
        result[col] = (
            table[col].reindex(result.index).astype("boolean")
            if table is not None
            else pd.Series(pd.NA, index=result.index, dtype="boolean")
        )
    member = result.in_trade_list | result.is_suspended
    conflict = result.in_trade_list & result.is_suspended
    matrix = result.is_suspended.notna() & result.is_st.notna()
    comparable = (
        result.known_previous_id & matrix & member & ~conflict & result.in_trade_list.notna()
    ).fillna(False)
    result["comparable"] = comparable
    result["reason"] = np.select(
        [
            (~result.in_previous).to_numpy(bool),
            (~result.known_previous_id).to_numpy(bool),
            result.in_trade_list.isna().to_numpy(bool),
            (~matrix).to_numpy(bool),
            conflict.fillna(False).to_numpy(bool),
            (~member).fillna(False).to_numpy(bool),
        ],
        [
            "unmatched_extra_code",
            "previous_identity_unverified",
            "trade_list_unavailable",
            "missing_status",
            "conflicting_membership",
            "absent_from_both_lists",
        ],
        default="early_observation_only",
    )
    if int(result.reason.eq("early_observation_only").sum()) != int(comparable.sum()):
        raise ValueError("premarket_coverage_inconsistent")
    total = len(prior)
    changed = {}
    for flag in ("is_st", "is_suspended"):
        old, new = result["previous_" + flag], result[flag]
        changed[flag] = dict(
            added=int((comparable & ~old & new).sum()),
            removed=int((comparable & old & ~new).sum()),
            missing=int((result.in_previous & new.isna()).sum()),
            true_observed=int((comparable & new).sum()),
        )
    counts = dict(
        previous=total,
        observed_rows=len(result),
        comparable=int(comparable.sum()),
        missing_or_conflicting=total - int(comparable.sum()),
        unmatched_extras=len(result) - total,
        roster_extras=int((~result.in_previous & member).sum()),
        overlaps=int(conflict.sum()),
        absent_from_both=int((result.in_previous & ~member).sum()),
        changes=changed,
        reasons={k: int(v) for k, v in result.reason.value_counts().items()},
    )
    return result.reset_index(), counts
