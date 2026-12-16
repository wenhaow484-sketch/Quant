"""冻结的盘前研究假设。排名只读取信号日及以前的普通收盘、成交额和证据标记。"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .stock_pools import MAIN, allowed

WINDOW = 11  # 11 个收盘对应 10 个收益，遇除权或更名证据不全时不跨断点计算。
LIQUIDITY = 100_000_000
METHODS = ("lower_volatility", "momentum", "short_reversal", "liquidity_control")
TIMES = ("trade_observed_at", "st_observed_at", "suspension_observed_at", "plain_received_at")
COLUMNS = (
    "stock_code", "trade_date", "in_trade_list", "entry_candidate", "is_suspended", "is_st",
    "identity_warning", "units_verified", "close", "pre_close", "amount_cny", *TIMES,
)


def policy():
    """固定所有方向、观察期、对照与拒绝条件。登记不产生交易授权。"""
    return dict(
        pool=MAIN, window=WINDOW, min_median_amount_cny=LIQUIDITY,
        methods=dict(lower_volatility="negative_sample_sd_of_10_simple_returns",
                     momentum="10_session_return", short_reversal="negative_3_session_return",
                     liquidity_control="median_amount_10_sessions"),
        full_universe_retained=True, tie_break="ascending_stock_code", descending=True,
        primary="lower_volatility", no_ex_post_substitution=True,
        controls=["cash", "equal_weight_eligible_price_reference", "liquidity_control"],
        timing=dict(timezone="Asia/Shanghai", cutoff_exclusive="09:15", signal="previous_verified_close",
                    required="dated_prior_receipts_and_audit_and_same_day_status_and_actions_and_limits"),
        design=dict(max_positions=3, primary_ranks=[1, 2, 3], fallback_ranks=[4, 5, 6], hold_sessions=5,
                    target_weight_per_position=0.10, max_entry_exposure=0.30,
                    buy_limit="min(verified_upper_band, floor_to_cent(previous_close * 1.01))",
                    exit_limit="verified_lower_band", unsold="keep_inventory_retry_next_open_with_fresh_evidence",
                    fallback="before_seal_only_replace_ineligible_in_rank_order_never_after_auction",
                    rebalance="at_expiry_then_fill_only_previously_empty_slots",
                    no_pyramiding=True, no_sell_proceeds_for_same_open=True, round_lot=100,
                    capacity_share=0.01, stress_capacity_share=0.005, slippage_bp_per_side=10,
                    stress_slippage_bp_per_side=20, fees="dated_actual_broker_and_all_statutory_charges",
                    risk_reduce_at=0.06, max_drawdown=0.10, no_risk_increase_at_limit=True,
                    stress="independent_path_including_stale_marks_and_blocked_exits"),
        validation=dict(past="development_only", temporal_holdout="future_after_separate_admission",
                        embargo_sessions=5, min_untouched_sessions=252, min_completed_trades=30,
                        immutable_full_failures=True, no_change_after_sealing=True,
                        require_full_pit=True, require_base_and_stress_drawdown_at_most=0.10,
                        net_above=["cash", "liquidity_control"], no_annualization_of_short_trials=True,
                        comparison="primary_only_other_families_exploratory",
                        failed_or_missing_evidence="no_order_no_approval"),
    )


def prepare(day, frame):
    """只允许白名单中的原始字段参与。缺值不转为正常交易或零收益。"""
    if (frame.empty or not frame["trade_date"].eq(pd.Timestamp(day)).all()
            or frame["stock_code"].isna().any() or frame["stock_code"].duplicated().any()):
        raise ValueError("study_invalid_roster")
    data = frame[list(COLUMNS)].set_index("stock_code").copy()
    for k in ("close", "pre_close", "amount_cny"):
        data[k] = pd.to_numeric(data[k], errors="raise").astype("float64")
    for field in ("in_trade_list", "entry_candidate", "is_suspended", "is_st", "identity_warning", "units_verified"):
        if not pd.api.types.is_bool_dtype(data[field]):
            raise ValueError("study_invalid_flag_" + field)
    for field in TIMES:
        # 日线资料里时间可以来自不同的时区，禁止推断无时区文本为 UTC。
        stamps = data[field].dropna()
        if not isinstance(stamps.dtype, pd.DatetimeTZDtype):
            if any(pd.Timestamp(v).tzinfo is None for v in stamps.unique()):
                raise ValueError("study_clock_requires_timezone")
        data[field] = pd.to_datetime(data[field], utc=True, format="mixed", errors="raise")
    data["safe"] = (
        data.in_trade_list.eq(True) & data.entry_candidate.eq(True) & data.units_verified.eq(True)
        & data.is_st.eq(False) & data.identity_warning.eq(False) & data.is_suspended.eq(False)
        & np.isfinite(data.close) & data.close.gt(0)
    ).fillna(False)
    data["complete_clock"] = data[list(TIMES)].notna().all(axis=1)
    data["received"] = data[list(TIMES)].max(axis=1)
    return data


def rank_window(days, frames, target, cutoff):
    """保留信号日本地全市场及每项排除原因。时钟单列，迟到的历史重建不能称作盘前记录。"""
    if (len(days) != WINDOW or sorted(set(days)) != days or days[-1] >= target
            or cutoff.tzinfo is None or cutoff.date().isoformat() != target):
        raise ValueError("invalid_study_dates")
    last = frames[days[-1]]
    symbols = last.index.sort_values()
    parts = [frames[d].reindex(symbols) for d in days]
    for part, day in zip(parts, days):
        if not part.trade_date.dropna().eq(pd.Timestamp(day)).all():
            raise ValueError("mismatched_study_window")

    def panel(column):
        return pd.concat([p[column] for p in parts], axis=1, keys=days)

    present = panel("trade_date").notna().all(axis=1)
    safe = panel("safe").eq(True).all(axis=1)
    close, refs = panel("close"), panel("pre_close")
    amount = panel("amount_cny").iloc[:, 1:]
    # 不用后复权价格跨批拼接。相邻收盘与除权参考值不同时整窗留痕。
    continuous = np.equal(close.to_numpy()[:, :-1], refs.to_numpy()[:, 1:]).all(axis=1)
    valid = np.isfinite(amount).all(axis=1) & amount.gt(0).all(axis=1)
    median = amount.median(axis=1, skipna=False).where(valid)
    universe = pd.Series([allowed(c, MAIN) for c in symbols], index=symbols)
    selected = present & universe & safe & continuous & valid & median.ge(LIQUIDITY)
    latest = panel("received").max(axis=1)
    timely = panel("complete_clock").eq(True).all(axis=1) & latest.lt(cutoff)
    result = pd.DataFrame(dict(
        trade_date=days[-1], target=target, allowed_board=universe, full_window=present,
        eligible_history=safe, consistent_reference=continuous, positive_amount=valid,
        median_amount_cny=median, clock_complete_and_timely=timely, last_input=latest,
        eligible=selected,
    ), index=symbols)
    result["reason"] = np.select(
        [~universe, ~present, ~safe, ~continuous, ~valid, median.lt(LIQUIDITY)],
        ["outside_board", "incomplete_history", "status_identity_price_or_units", "reference_break",
         "amount_incomplete", "below_liquidity_floor"], default="historical_candidate")
    safe_close = close.where(close.gt(0) & np.isfinite(close))
    scores = {
        "lower_volatility": -safe_close.pct_change(axis=1, fill_method=None).iloc[:, 1:].std(
            axis=1, ddof=1, skipna=False),
        "momentum": safe_close.iloc[:, -1] / safe_close.iloc[:, 0] - 1,
        "short_reversal": 1 - safe_close.iloc[:, -1] / safe_close.iloc[:, -4],
        "liquidity_control": median,
    }
    if tuple(scores) != METHODS:
        raise ValueError("inconsistent_study_family")
    for name, score in scores.items():
        result[name] = score.where(selected)
        if not np.isfinite(result.loc[selected, name]).all():
            raise ValueError("invalid_study_score")
        result[name + "_rank"] = result[name].rank(ascending=False, method="first").astype("Int64")
    return result.reset_index()
