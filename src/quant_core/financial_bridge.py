"""基于冻结的财务与日线快照复核跨月衔接。只在内存生成历史估值子集，不更新任何发布。"""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd

from . import closing_finance, data_api
from .closing_finance_sources import checked_raw, reduce_caps
from .datasets.daily import closing_dates
from .financial_bridge_labels import KEY, audit_labels
from .forward_finance_inputs import cap_frame
from .infra.publication import PublicationReader
from .ml_finance_panel import FEATURE_NAMES
from .reference_quality import check_keys

VALUATIONS = [FEATURE_NAMES[x] for x in ("size", "ep", "bp")]
RAW_KEY = ["trade_date", "stock_code"]
CLOCKS = ["cap_received_at", "filings_received_at", "disclosures_received_at", "finance_checked_at"]
ZONE = "Asia/Shanghai"


def _counts(mask):
    count = int(mask.fillna(False).sum())
    return dict(
        rows=len(mask),
        present=count,
        missing=len(mask) - count,
        missing_fraction=(len(mask) - count) / len(mask) if len(mask) else None,
    )


def _coverage(frame, columns):
    finite = np.isfinite(frame[columns])
    return {k: _counts(finite[k]) for k in columns} | {"joint": _counts(finite.all(axis=1))}


def _check_keys(frame, daily):
    check_keys(frame, RAW_KEY)
    check_keys(frame, ["trade_date", "security_id"])
    check_keys(daily, RAW_KEY)
    check_keys(daily, ["trade_date", "security_id"])
    if (
        len(frame) != len(daily)
        or not pd.MultiIndex.from_frame(frame[KEY]).isin(pd.MultiIndex.from_frame(daily[KEY])).all()
    ):
        raise ValueError("财务与日线身份或覆盖不一致")


def _check_anchor(anchor, old):
    """用旧版月末金额独立验算三项口径，保留亏损和双侧空值。"""
    prior = old.loc[old.trade_date.eq(old.trade_date.max())]
    _check_keys(anchor, prior)
    amounts = anchor.merge(prior[KEY + VALUATIONS], on=KEY, validate="one_to_one")
    cap = amounts.vendor_positive_market_cap_cny
    if (cap.notna() & (~np.isfinite(cap) | cap.le(0))).any():
        raise ValueError("旧版月末没有正市值依据")
    for name, expected in zip(
        VALUATIONS, (np.log(cap), amounts.parent_profit_ttm_cny / cap, amounts.ordinary_book_cny / cap)
    ):
        # 仅容许不同数学库的浮点末位差异，严禁用近似数补原有空值。
        if not np.isclose(
            expected, amounts[name], rtol=4 * np.finfo(float).eps, atol=0, equal_nan=True
        ).all():
            raise ValueError(f"旧版月末金额无法复原 {name}")


def _seams(daily):
    result = []
    previous = None
    for _, month in daily.groupby(daily.trade_date.dt.to_period("M")):
        current = month.loc[month.trade_date.eq(month.trade_date.min())].set_index("stock_code")
        if previous is not None:
            shared = previous.index.intersection(current.index)
            result.append(
                dict(
                    before=str(previous.trade_date.max().date()),
                    after=str(current.trade_date.min().date()),
                    shared_codes=len(shared),
                    added=len(current) - len(shared),
                    removed=len(previous) - len(shared),
                    identity_changes=int(
                        previous.loc[shared, "security_id"].ne(current.loc[shared, "security_id"]).sum()
                    ),
                )
            )
        previous = month.loc[month.trade_date.eq(month.trade_date.max())].set_index("stock_code")
    return result


def _caps(reader, refs, first, last):
    """重读本批市值回执，复用重复观测冲突规则。禁止调用带补采分支的 get_caps。"""
    observations = []
    for ref in refs:
        for row in reader.json(ref)["results"]:
            task = row["task"]
            params = task["params"]
            if (
                task["method"] == "get_factor"
                and "market_cap" in params["factors"]
                and params["start_date"] <= last
                and params["end_date"] >= first
                and row["status"] in ("OK", "EMPTY")
            ):
                values = cap_frame(checked_raw(reader, row), task, row)
                if not values.empty:
                    observations.append(values.loc[values.cap_day.between(first, last)])
    return reduce_caps(observations)


def _match(left, right, columns):
    a, b = left[columns], right[columns]
    equal = a.eq(b).fillna(False) | (a.isna() & b.isna())
    return equal.all(axis=1)


def _replay(reader, close, raw, anchor, books, proofs):
    """按每个交易日自己的底稿复算归母 TTM 和普通股权益，同期出现的不同版本不得混用。"""
    rows = []
    previous = None
    ids = anchor.set_index("stock_code", verify_integrity=True).security_id
    for stamp, group in raw.groupby("trade_date", sort=True):
        day = str(stamp.date())
        item = close["days"][day]
        source = reader.json(item["source"])
        meta = source["finance"]
        ref = meta["source"]
        if source["trade_date"] != day or item["summary"]["securities"] != len(group):
            raise ValueError(f"盘后凭证或行数不符 {day}")
        if previous != ref:
            manifest = reader.json(ref)
            if manifest["kind"] != "closing_finance_v1" or any(manifest[k] != v for k, v in proofs.items()):
                raise ValueError(f"财务底稿与历史上游不匹配 {day}")
            reports, disclosures = [
                data_api.read_pinned_parquet(reader.file(manifest[k]))
                for k in ("versions", "disclosure_dates")
            ]
            receipt_clocks = pd.DataFrame(
                {
                    "filings_received_at": reports.groupby("symbol").received_at.max(),
                    "disclosures_received_at": disclosures.groupby("symbol").received_at.max(),
                }
            )
            caps = _caps(reader, manifest["cap_receipts"], day, manifest["through"])
            previous = ref
        if manifest["through"] < day or pd.Timestamp(manifest["checked_at"]) > pd.Timestamp(
            meta["checked_at"]
        ):
            raise ValueError(f"财务核查时点不符 {day}")
        # 截至信号日前一天的披露。未来报告或更正不得影响历史组成项的筛选。
        boundary = stamp.strftime("%Y%m%d")
        filings = reports.loc[reports.date.astype(str).lt(boundary)]
        visible = disclosures.loc[disclosures.actual_disclosure_date.astype(str).lt(boundary)]
        oracle = closing_finance.daily_finance(
            day,
            group.stock_code,
            ids,
            filings,
            visible,
            anchor,
            books,
            caps,
            meta["checked_at"],
            manifest["pending_codes"],
        ).set_index("stock_code", verify_integrity=True)
        observed = group.set_index("stock_code", verify_integrity=True).copy()
        oracle = oracle.reindex(observed.index)
        observed["receipt_matches"] = _match(
            observed,
            receipt_clocks.reindex(observed.index),
            ["filings_received_at", "disclosures_received_at"],
        ) & observed.finance_checked_at.eq(pd.Timestamp(meta["checked_at"]))
        observed["cap_matches"] = _match(
            observed, oracle, ["market_cap_cny", "market_cap_reason", "cap_batch", "cap_received_at"]
        )
        shared = _match(
            observed,
            oracle,
            [
                "report_period",
                "disclosure_date",
                "report_version_date",
                "report_adjustment_observed",
                "finance_checked",
                "finance_check_reason",
                "finance_checked_at",
            ],
        ) & observed.index.isin(manifest["codes"])
        observed["ep_matches"] = shared & _match(
            observed, oracle, ["ep", "parent_profit_ttm_cny", "ep_state", "ep_annual_csmar_date"]
        )
        observed["bp_matches"] = shared & _match(observed, oracle, ["bp", "ordinary_book_cny", "bp_state"])
        observed["retry_pending"] = bool(item["summary"]["retry_pending"] or meta["retry_pending"])
        observed["source_sha256"] = item["source"]["sha256"]
        observed["finance_sha256"] = ref["sha256"]
        rows.append(observed.reset_index())
    return pd.concat(rows, ignore_index=True)


def _derive(frame, ids, calendar):
    """保留所有证券日。公告次日和 250 天仅约束历史回放，实际到件时钟单列。"""
    result = frame.copy()
    sessions = pd.Series(pd.DatetimeIndex(calendar))
    if (
        not sessions.is_monotonic_increasing
        or not sessions.is_unique
        or not result.trade_date.isin(sessions).all()
    ):
        raise ValueError("估值核对需要独立连续交易日历")
    next_day = result.trade_date.map(sessions.shift(-1).set_axis(sessions))
    result["decision_cutoff"] = next_day.dt.tz_localize(ZONE) + pd.Timedelta(hours=9, minutes=15)
    after_close = result.trade_date.dt.tz_localize(ZONE) + pd.Timedelta(hours=15)
    cap_time_ok = result.cap_received_at.ge(after_close) & result.cap_received_at.le(
        result.finance_checked_at
    )
    result["known_identity"] = result.identity_warning.eq(False) & result.stock_code.map(ids).eq(
        result.security_id
    )
    cap_ok = (
        result.known_identity
        & result.cap_matches
        & ~result.retry_pending
        & cap_time_ok
        & result.market_cap_reason.eq("ok")
        & np.isfinite(result.market_cap_cny)
        & result.market_cap_cny.gt(0)
    )
    receipt = (
        result.receipt_matches
        & result.filings_received_at.le(result.finance_checked_at)
        & result.disclosures_received_at.le(result.finance_checked_at)
    )
    result["receipts_before_0915"] = (
        receipt & result.cap_matches & cap_time_ok & result.finance_checked_at.lt(result.decision_cutoff)
    )
    result["report_clock_ok"] = (
        (result.trade_date - result.report_period).dt.days.between(0, 250)
        & result.disclosure_date.ge(result.report_period)
        & result.report_version_date.ge(result.disclosure_date)
        & result.report_version_date.lt(result.trade_date)
    )
    checked = (
        cap_ok
        & receipt
        & result.report_clock_ok
        & result.finance_checked.eq(True)
        & result.finance_check_reason.eq("version_keys_and_disclosures_checked")
    )
    result[FEATURE_NAMES["size"]] = np.log(result.market_cap_cny.where(cap_ok))
    for name, numerator, states in (
        ("ep", "parent_profit_ttm_cny", ["verified_parent_ttm", "verified_parent_ttm_csmar_annual_date"]),
        ("bp", "ordinary_book_cny", ["verified_ordinary_book", "same_edition_csmar_ordinary_book"]),
    ):
        ok = checked & result[name + "_matches"] & result[name + "_state"].isin(states)
        if name == "ep":
            annual = result.ep_annual_csmar_date
            ok &= annual.isna() | annual.lt(result.trade_date)
        ratio = result[numerator] / result.market_cap_cny.where(cap_ok)
        result[FEATURE_NAMES[name]] = ratio.where(ok & np.isfinite(ratio) & ratio.eq(result[name]))
    return result


def _summary(frame):
    return dict(
        sessions=frame.trade_date.nunique(),
        rows=len(frame),
        securities=frame.stock_code.nunique(),
        published=_coverage(frame, ["market_cap_cny", "ep", "bp"]),
        historical_replay=_coverage(frame, VALUATIONS),
        checked=_counts(frame.finance_checked),
        prior_identity=_counts(frame.known_identity),
        component_replay={k: _counts(frame[k + "_matches"]) for k in ("cap", "ep", "bp", "receipt")},
        main_report_clock=_counts(frame.report_clock_ok),
        timely_receipt_days=sorted(
            frame.loc[frame.receipts_before_0915, "trade_date"].dt.strftime("%Y-%m-%d").unique()
        ),
        receipts_before_next_0915=_counts(frame.receipts_before_0915),
        unknown_cutoff=int(frame.decision_cutoff.isna().sum()),
        joint_with_timely_receipts=int(
            (frame[VALUATIONS].notna().all(axis=1) & frame.receipts_before_0915).sum()
        ),
        reasons={k: frame[k].value_counts().to_dict() for k in ("market_cap_reason", "ep_state", "bp_state")},
    )


def financial_bridge(settings, *, through, anchor_month="2026-10"):
    """返回历史估值回放和审计。前者不含收益、不替代八项 PIT、不得当作当时已封存的信号。"""
    through = date.fromisoformat(through).isoformat()
    period = pd.Period(anchor_month, freq="M")
    start = str((period + 1).start_time.date())
    snapshot = data_api.freeze_snapshot(settings, domains=("daily", "financial_pit"))
    reader = PublicationReader(settings)
    pins = snapshot["datasets"]["daily"]
    financial = snapshot["datasets"]["financial_pit"]
    market = reader.json(pins["market"])
    close = reader.json(pins["closing"])
    canonical = reader.json(financial["canonical"])
    if (
        max(canonical["months"]) != anchor_month
        or max(market["months"]) != anchor_month
        or close["tracking_from"] != start
        or not start <= through <= close["as_of"]
    ):
        raise ValueError("历史财务、行情与盘后跟踪区间未衔接")
    daily = data_api.read_daily(
        settings, day_from=str(period.start_time.date()), day_to=through, snapshot=snapshot, strict=True
    )
    old = data_api.read_financial(settings, month=anchor_month, snapshot=snapshot)
    _check_keys(old, daily.loc[daily.trade_date.lt(start)])
    raw = data_api.read_closing_range(
        settings, day_from=start, day_to=through, snapshot=snapshot, strict=True
    )
    if raw.empty:
        raise ValueError("区间没有已收盘交易日")
    recent = daily.loc[daily.trade_date.ge(start)]
    raw = raw.drop(columns="identity_warning").merge(
        recent[KEY + ["identity_warning"]], on=RAW_KEY, how="left", validate="one_to_one"
    )
    _check_keys(raw, recent)
    anchor, books, proofs = closing_finance._book_sources(settings, reader, start)
    if (
        proofs["anchor_panel"] != financial["upstream"]
        or proofs["anchor_month"] != canonical["months"][anchor_month]["upstream_target_recovery"]
    ):
        raise ValueError("历史底稿与冻结的 PIT 版本不同")
    _check_anchor(anchor, old)
    calendar = closing_dates(settings, close, start, through[:4] + "-12-31")
    if not calendar:
        raise ValueError("缺少交易所日历")
    result = _derive(
        _replay(reader, close, raw, anchor, books, proofs),
        anchor.set_index("stock_code").security_id,
        calendar,
    )
    report = dict(
        kind="financial_bridge_audit_v1",
        through=through,
        research_ready=False,
        prospective=False,
        scope="historical_valuation_replay",
        snapshot_sha256=snapshot["sha256"],
        versions=dict(
            market=pins["market"]["sha256"],
            closing=pins["closing"]["sha256"],
            canonical=financial["canonical"]["sha256"],
            upstream=financial["upstream"]["sha256"],
            anchor_data=old.attrs["source_sha256"],
            statements=proofs["statements"]["sha256"],
        ),
        anchor=dict(
            month=anchor_month,
            months=len(canonical["months"]),
            rows=len(old),
            month_end_valuation_rows_checked=len(anchor),
            price_volume_valid=int(old.price_volume_valid.sum()),
            coverage=_coverage(old, list(FEATURE_NAMES.values())),
            price_volume_coverage=_coverage(old.loc[old.price_volume_valid], list(FEATURE_NAMES.values())),
        ),
        seams=_seams(daily),
        total=_summary(result),
        monthly={k: _summary(g) for k, g in result.groupby(result.trade_date.dt.strftime("%Y-%m"))},
        labels=audit_labels(settings, reader, snapshot, daily, market, close, anchor_month),
        unavailable_features=[name for name in FEATURE_NAMES.values() if name not in VALUATIONS],
        requirements=[
            "按主报告期逐科目补齐其他五项的历史金额、披露与更正证据，复建原量价口径后再验收八项。",
            "须单独核实决策前封存版本和信息时点。回执准时只是一项必要条件。",
            "到期但缺跨月上下文的收益需同尺度复权报价、稳定身份与交易状态。原版本不回填。",
        ],
    )
    columns = (
        KEY
        + VALUATIONS
        + [
            "source_sha256",
            "finance_sha256",
            "report_period",
            "disclosure_date",
            "report_version_date",
            "ep_annual_csmar_date",
            "ep_state",
            "bp_state",
            "market_cap_reason",
            "known_identity",
            "cap_matches",
            "ep_matches",
            "bp_matches",
            "receipt_matches",
            "report_clock_ok",
            "retry_pending",
            "decision_cutoff",
            "receipts_before_0915",
            *CLOCKS,
        ]
    )
    subset = result[columns].copy()
    subset.attrs.update(
        dataset=report["scope"],
        research_ready=False,
        prospective=False,
        snapshot_sha256=snapshot["sha256"],
        versions=report["versions"],
    )
    return subset, report


def audit_financial_bridge(settings, *, through, anchor_month="2026-10"):
    """只返回汇总，不登记或发布任何版本。"""
    return financial_bridge(settings, through=through, anchor_month=anchor_month)[1]
