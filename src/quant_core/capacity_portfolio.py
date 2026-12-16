"""市值中性化因子诊断与接入真实开盘集合竞价容量的 30–50 股组合回测引擎。

严格遵守防前视与可交易性红线：
1. 股票池统一走 `universe_rules.eligible_universe()`（显式过滤 ST、停牌、身份异常与流动性底线）；
2. 单因子检验同时输出原始与对数市值 OLS 正交化残差 RankIC、Newey-West (lag=20) t-stat 与 BH-FDR；
3. 开盘撮合接入已独立核准的 `opening_auction_daily`（`verification_status='verified'`）真实竞价量额，
   采用因果盘前限额 + 实际竞价参与率上限 + 平方根冲击滑点 + 历史分段印花税/过户费 + 置零压力净值。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import calendar
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import platform
from types import SimpleNamespace
from typing import Any

import duckdb
import numpy as np
import pandas as pd

from .config import Settings, load_settings
from .capacity_inputs import (
    FINANCE_COLUMNS, KIND as STUDY_KIND, capture_inputs, listed_sessions,
    listing_evidence, pinned_inputs_ref, study_code, validate_frozen_inputs,
)
from .data_api import read_financial, read_pinned_auction_capacity, read_pinned_parquet
from .infra.publication import update_pointer, write_object
from .infra.publication import PublicationReader
from .research_stats import (
    TrialLedger,
    benjamini_hochberg_fdr,
    causal_capacity_limit,
    classify_capacity_realism,
    neutralize_cross_section,
    newey_west_tstat,
    realistic_trade_cost,
)
from .universe_rules import UniverseFilterConfig, eligible_universe

LOADED_CODE, LOADED_SOURCES = study_code()

FACTOR_SPECS: tuple[tuple[str, str, int], ...] = (
    ("low_amount", "低成交金额 (-log 20日均额)", 1),
    ("rev_mom_20", "20日反转 (-mom_20)", 1),
    ("low_vol_20", "低20日波动 (-realized_vol_20)", 1),
    ("low_amt_ratio", "量能收缩 (-amount_ratio_5_20)", 1),
    ("ep", "归母盈利收益率 (EP)", 1),
    ("bp", "归母普通股账面市值比 (BP)", 1),
    ("roe", "归母净资产收益率 (ROE)", 1),
)


@dataclass(frozen=True)
class PortfolioConfig:
    name: str
    label: str
    score_col: str
    max_positions: int = 30
    hold_rank_buffer: int = 60
    rebalance_interval: int = 5
    initial_cash: float = 1_000_000.0
    min_avg_amount_20d_cny: float | None = 30_000_000.0
    min_listed_sessions: int = 60
    use_auction_capacity: bool = True
    daily_cap_rate: float = 0.01
    causal_auction_cap_rate: float = 0.15
    execution_auction_cap_rate: float = 0.20
    commission_rate: float = 0.0001
    min_commission: float = 5.0
    transfer_rate: float = 0.00001
    base_slippage_rate: float = 0.001
    impact_coeff: float = 0.005
    buy_cap_multiple: float = 1.03
    tie_salt: str = "quant-capacity-study-v1"
    score_mask_col: str | None = None


@dataclass
class _Position:
    security_id: str
    stock_code: str
    entry_date: str
    entry_open: float
    entry_post: float
    shares: int
    basis: float
    chain: str
    mark: float
    mark_date: str


def _month_end_day(month: str) -> str:
    """按实际日历计算 YYYY-MM 的月末日期，避免 2/4/6/9/11 月拼出非法 31 日。"""
    year_s, mon_s = month.split("-")
    year, mon = int(year_s), int(mon_s)
    last_dom = calendar.monthrange(year, mon)[1]
    return f"{year:04d}-{mon:02d}-{last_dom:02d}"


def _price_limit_pct(stock_code: str, is_st: bool) -> float:
    code = str(stock_code or "").upper()
    if code.startswith(("300", "301", "688", "689")):
        return 0.20
    if is_st:
        return 0.05
    return 0.10


def _statutory_limits(prev_close: float | None, stock_code: str, is_st: bool) -> tuple[float | None, float | None]:
    if prev_close is None or not (math.isfinite(prev_close) and prev_close > 0):
        return None, None
    pct = _price_limit_pct(stock_code, is_st)
    return round(prev_close * (1.0 + pct), 2), round(prev_close * (1.0 - pct), 2)


def _identity_tie_score(trade_date: str, security_id: str, salt: str) -> float:
    digest = hashlib.sha256(f"{salt}|{trade_date}|{security_id}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


def _rank_zscore(series: pd.Series) -> pd.Series:
    valid = series.dropna()
    if len(valid) < 5:
        return pd.Series(np.nan, index=series.index, dtype=float)
    pct = valid.rank(method="average", pct=True)
    centered = (pct - 0.5) / 0.28867513459481287  # Uniform(0,1) 标准差归一化
    out = pd.Series(np.nan, index=series.index, dtype=float)
    out.loc[valid.index] = centered
    return out


def _spearman_corr(x: np.ndarray, y: np.ndarray) -> float:
    mask = np.isfinite(x) & np.isfinite(y)
    if int(mask.sum()) < 20:
        return math.nan
    rx = pd.Series(x[mask]).rank(method="average").to_numpy(dtype=float)
    ry = pd.Series(y[mask]).rank(method="average").to_numpy(dtype=float)
    rx = rx - rx.mean()
    ry = ry - ry.mean()
    denom = math.sqrt(float(np.dot(rx, rx) * np.dot(ry, ry)))
    if denom <= 0.0:
        return math.nan
    return float(np.dot(rx, ry) / denom)


def _dynamic_slippage(
    fill_amount: float,
    auction_amount: float | None,
    *,
    base_rate: float,
    impact_coeff: float,
    use_auction_capacity: bool,
) -> float:
    if not use_auction_capacity or auction_amount is None or auction_amount <= 0:
        return base_rate
    participation = min(1.0, max(0.0, fill_amount / auction_amount))
    return base_rate + impact_coeff * math.sqrt(participation)


def _lot_units(budget: float, limit_price: float, stock_code: str) -> int:
    if not (math.isfinite(budget) and budget > 0 and math.isfinite(limit_price) and limit_price > 0):
        return 0
    raw = int(budget // limit_price)
    if stock_code.startswith("688"):
        return raw if raw >= 200 else 0
    return (raw // 100) * 100


def evaluate_factors(
    panel: pd.DataFrame,
    *,
    label_col: str = "label_open_post_20",
    size_col: str = "vendor_log_market_cap",
    min_avg_amount_20d_cny: float | None = 30_000_000.0,
    min_listed_sessions: int = 60,
    horizon: int = 20,
    ledger: TrialLedger | None = None,
    window_label: str = "2021-02..2026-10",
    input_sha256: str | None = None,
) -> list[dict[str, Any]]:
    """逐日计算各因子的原始及市值中性化残差 RankIC、Newey-West t 统计量与 BH-FDR。"""
    cfg = UniverseFilterConfig(
        min_listed_sessions=min_listed_sessions,
        min_avg_amount_20d_cny=min_avg_amount_20d_cny,
    )
    elig = eligible_universe(panel, cfg)
    sub = panel.loc[elig].reset_index(drop=True)
    y_all = pd.to_numeric(sub[label_col], errors="coerce").to_numpy(dtype=float)
    keep_y = np.isfinite(y_all)
    sub = sub.loc[keep_y].reset_index(drop=True)
    y_all = y_all[keep_y]
    size_all = pd.to_numeric(sub[size_col], errors="coerce").to_numpy(dtype=float)
    factor_arrays = {
        name: pd.to_numeric(sub[name], errors="coerce").to_numpy(dtype=float) * sign
        for name, _, sign in FACTOR_SPECS
        if name in sub.columns
    }

    daily_raw: dict[str, list[float]] = {name: [] for name, _, _ in FACTOR_SPECS}
    daily_neu: dict[str, list[float]] = {name: [] for name, _, _ in FACTOR_SPECS}

    for _, idx_arr in sub.groupby("trade_date", sort=True).indices.items():
        y = y_all[idx_arr]
        s_day = size_all[idx_arr]
        s_fin = np.isfinite(s_day)
        for name, arr in factor_arrays.items():
            v = arr[idx_arr]
            raw_ic = _spearman_corr(v, y)
            if math.isfinite(raw_ic):
                daily_raw[name].append(raw_ic)
            valid = s_fin & np.isfinite(v)
            if int(valid.sum()) >= 20:
                xv = s_day[valid]
                yv = v[valid]
                xm = xv - xv.mean()
                denom = float(np.dot(xm, xm))
                beta = float(np.dot(xm, yv - yv.mean())) / denom if denom > 0 else 0.0
                resid = (yv - yv.mean()) - beta * xm
                neu_ic = _spearman_corr(resid, y[valid])
                if math.isfinite(neu_ic):
                    daily_neu[name].append(neu_ic)

    raw_nw = {name: newey_west_tstat(daily_raw[name], lag=horizon) for name, _, _ in FACTOR_SPECS}
    neu_nw = {name: newey_west_tstat(daily_neu[name], lag=horizon) for name, _, _ in FACTOR_SPECS}
    raw_p = {k: v.p_value_two_sided for k, v in raw_nw.items() if math.isfinite(v.p_value_two_sided)}
    neu_p = {k: v.p_value_two_sided for k, v in neu_nw.items() if math.isfinite(v.p_value_two_sided)}
    raw_q = benjamini_hochberg_fdr(raw_p)
    neu_q = benjamini_hochberg_fdr(neu_p)
    batch_m = len(neu_p)

    trial_ids: dict[str, str] = {}
    if ledger is not None:
        from .infra.hashing import fingerprint
        if input_sha256 is None:
            rows_hash = pd.util.hash_pandas_object(panel, index=False).to_numpy().tobytes()
            input_sha256 = fingerprint([panel.columns.tolist(), panel.dtypes.astype(str).tolist(),
                                        hashlib.sha256(rows_hash).hexdigest()])
        protocol = dict(inputs=input_sha256, code=fingerprint(LOADED_CODE), label=label_col, size=size_col,
                        universe=asdict(cfg), method="daily_ols_size_residual_spearman_nw_v1")
        trial_ids, cum_q_map, cum_m = ledger.neutralized_batch(
            window=window_label, horizon=horizon, protocol=protocol,
            results={name: (sign,neu_nw[name]) for name,_,sign in FACTOR_SPECS},
        )
    else:
        cum_q_map, cum_m = {}, batch_m

    rows: list[dict[str, Any]] = []
    for name, title, _ in FACTOR_SPECS:
        rn, nn = raw_nw[name], neu_nw[name]
        batch_q_val = neu_q.get(name)
        cum_q_val = cum_q_map.get(trial_ids[name]) if name in trial_ids else batch_q_val
        effective_q = cum_q_val if cum_q_val is not None else 1.0
        admitted_neu = bool(math.isfinite(nn.t_stat) and nn.t_stat >= 3.0 and effective_q < 0.05 and nn.mean > 0)
        rows.append(
            {
                "factor": name,
                "trial_id": trial_ids.get(name),
                "label": title,
                "raw_days": rn.n_obs,
                "raw_rank_ic": None if not math.isfinite(rn.mean) else round(rn.mean, 5),
                "raw_nw_t": None if not math.isfinite(rn.t_stat) else round(rn.t_stat, 3),
                "raw_fdr_q": None if name not in raw_q else round(raw_q[name], 5),
                "neutral_days": nn.n_obs,
                "neutral_rank_ic": None if not math.isfinite(nn.mean) else round(nn.mean, 5),
                "neutral_nw_t": None if not math.isfinite(nn.t_stat) else round(nn.t_stat, 3),
                "neutral_fdr_q": None if batch_q_val is None else round(batch_q_val, 5),
                "batch_fdr_m": batch_m,
                "cumulative_fdr_q": None if cum_q_val is None else round(cum_q_val, 5),
                "cumulative_fdr_m": cum_m,
                "passes_strict_neutral_gate": admitted_neu,
            }
        )
    return rows


def add_neutralized_composite_score(
    panel: pd.DataFrame,
    *,
    components: Sequence[str] = ("rev_mom_20", "low_vol_20", "low_amt_ratio", "ep", "bp"),
    size_col: str = "vendor_log_market_cap",
    out_col: str = "size_neutral_combo",
    hash_col: str = "identity_hash_score",
    tie_salt: str = "quant-capacity-study-v1",
) -> pd.DataFrame:
    """在每日横截面上先做市值 OLS 正交化，再等权合成多因子标准分，同时生成无信号哈希基线分。"""
    df = panel.reset_index(drop=True).copy()
    present = [c for c in components if c in df.columns]
    size_all = pd.to_numeric(df[size_col], errors="coerce").to_numpy(dtype=float)
    comp_mats = {c: pd.to_numeric(df[c], errors="coerce").to_numpy(dtype=float) for c in present}
    combo_arr = np.full(len(df), np.nan, dtype=float)
    min_needed = min(3, len(present)) if present else 1

    for _, idx_arr in df.groupby("trade_date", sort=False).indices.items():
        s_day = size_all[idx_arr]
        s_fin = np.isfinite(s_day)
        z_stack: list[np.ndarray] = []
        for col in present:
            y_day = comp_mats[col][idx_arr]
            valid = s_fin & np.isfinite(y_day)
            n_val = int(valid.sum())
            z_out = np.full(len(idx_arr), np.nan, dtype=float)
            if n_val >= 20:
                xv = s_day[valid]
                yv = y_day[valid]
                xm = xv - xv.mean()
                denom = float(np.dot(xm, xm))
                beta = float(np.dot(xm, yv - yv.mean())) / denom if denom > 0 else 0.0
                resid = (yv - yv.mean()) - beta * xm
                ranks = pd.Series(resid).rank(method="average", pct=True).to_numpy(dtype=float)
                z_out[valid] = (ranks - 0.5) / 0.28867513459481287
            z_stack.append(z_out)
        if z_stack:
            mat = np.column_stack(z_stack)
            cnt = np.isfinite(mat).sum(axis=1)
            sums = np.nansum(mat, axis=1)
            day_score = np.where(cnt >= min_needed, sums / np.maximum(cnt, 1), np.nan)
            combo_arr[idx_arr] = day_score

    df[out_col] = combo_arr
    df[hash_col] = [
        _identity_tie_score(str(d), str(sid), tie_salt)
        for d, sid in zip(df["trade_date"], df["security_id"])
    ]
    return df


def simulate_capacity_portfolio(
    panel: pd.DataFrame,
    config: PortfolioConfig,
) -> dict[str, Any]:
    """在统一日频面板上运行严格因果、可选接入真实开盘竞价容量的组合回测。

    时间序：
    - 信号日 t 收盘后计算排名与卖出/买入意向，单笔预算受盘前因果均额/竞价均额约束；
    - 成交日 t+1 开盘按实际开盘价与（开启时）已核准开盘竞价实测金额撮合，不允许使用当日卖出款回买；
    - 收盘按后复权收盘价估值，停牌或断链保留持仓并同步计算置零压力净值 `stress_equity`。
    """
    dates = sorted(panel["trade_date"].astype(str).unique().tolist())
    if len(dates) < 2:
        raise ValueError("回测面板至少需要 2 个交易日")

    elig_cfg = UniverseFilterConfig(
        min_listed_sessions=config.min_listed_sessions,
        min_avg_amount_20d_cny=config.min_avg_amount_20d_cny,
    )
    df = panel.reset_index(drop=True).copy()
    df["trade_date"] = df["trade_date"].astype(str)
    elig_arr = eligible_universe(df, elig_cfg).to_numpy(dtype=bool)
    score_all = pd.to_numeric(df[config.score_col], errors="coerce").to_numpy(dtype=float)
    mask_score_all = (
        np.isfinite(pd.to_numeric(df[config.score_mask_col], errors="coerce").to_numpy(dtype=float))
        if config.score_mask_col and config.score_mask_col in df.columns
        else np.ones(len(df), dtype=bool)
    )
    sid_all = df["security_id"].astype(str).to_numpy()
    tie_all = (
        df["identity_hash_score"].to_numpy(dtype=float)
        if "identity_hash_score" in df.columns
        else np.array([_identity_tie_score(d, s, config.tie_salt) for d, s in zip(df["trade_date"], sid_all)])
    )

    day_indices = df.groupby("trade_date", sort=False).indices
    # 预先按交易日构建 security_id -> 行下标 字典，每日查询仅 O(持仓数) 而非 O(全市场5000股)
    day_sid_pos: dict[str, dict[str, int]] = {
        day: {str(sid_all[p]): int(p) for p in idx_arr}
        for day, idx_arr in day_indices.items()
    }
    # 严禁在开盘撮合阶段读取当日 high/low/close（消除盘中/收盘未来信息泄露）
    col_arrays = {
        c: df[c].to_numpy()
        for c in (
            "stock_code",
            "open",
            "close",
            "prev_close",
            "open_post",
            "close_post",
            "post_chain",
            "amount_cny",
            "avg_amount_20d_cny",
            "auction_amount_cny",
            "auction_verified",
            "avg_auction_20d_cny",
            "is_st",
            "is_suspended",
            "identity_warning",
            "trade_status_native",
        )
        if c in df.columns
    }

    def _row_view(pos: int) -> Any:
        return SimpleNamespace(**{k: arr[pos] for k, arr in col_arrays.items()})

    cash = float(config.initial_cash)
    holdings: dict[str, _Position] = {}
    nav_rows: list[dict[str, Any]] = []
    orders: list[dict[str, Any]] = []
    scored_counts: list[int] = []

    for idx in range(1, len(dates)):
        sig_day = dates[idx - 1]
        exec_day = dates[idx]
        sig_pos = day_indices[sig_day]
        sig_sid_map = day_sid_pos[sig_day]
        exec_sid_map = day_sid_pos[exec_day]

        is_rebalance = ((idx - 1) % config.rebalance_interval) == 0
        rank_map: dict[str, int] = {}
        sells: list[str] = []
        buys: list[str] = []
        if is_rebalance:
            s_valid_mask = elig_arr[sig_pos] & np.isfinite(score_all[sig_pos]) & mask_score_all[sig_pos]
            valid_pos = sig_pos[s_valid_mask]
            scored_counts.append(int(valid_pos.size))
            if valid_pos.size:
                order_idx = np.lexsort((-tie_all[valid_pos], -score_all[valid_pos]))
                ranked_pos = valid_pos[order_idx]
                ranked_sids = [str(sid_all[p]) for p in ranked_pos]
            else:
                ranked_sids = []
            rank_map = {sid: rank_i for rank_i, sid in enumerate(ranked_sids, 1)}
            for sid in sorted(holdings):
                rk = rank_map.get(sid)
                if rk is None or rk > config.hold_rank_buffer:
                    sells.append(sid)
            slots = config.max_positions - len(holdings)
            if slots > 0 and ranked_sids:
                for sid in ranked_sids:
                    if sid not in holdings:
                        buys.append(sid)
                        if len(buys) >= slots:
                            break

        # 仅为涉及的几十只股票按 O(1) 索引构造行视图
        needed_sids = set(holdings) | set(buys) | set(sells)
        sig_lookup: dict[str, Any] = {
            sid: _row_view(sig_sid_map[sid]) for sid in needed_sids if sid in sig_sid_map
        }
        exec_lookup: dict[str, Any] = {
            sid: _row_view(exec_sid_map[sid]) for sid in needed_sids if sid in exec_sid_map
        }

        pre_open_cash = cash
        target_budget = pre_open_cash / max(1, len(buys)) if buys else 0.0
        gross_traded = 0.0
        day_costs = 0.0

        # 1. 先尝试卖出（严格按开盘时刻已知信息 + 整数股数结算，卖出回款当日不可用于同一开盘买单）
        for sid in sells:
            pos = holdings[sid]
            sig = sig_lookup.get(sid)
            bar = exec_lookup.get(sid)
            prev_close = _finite_pos(getattr(bar, "prev_close", None)) or _finite_pos(getattr(sig, "close", None))
            reason = _sell_block_reason(bar, pos, config.use_auction_capacity, prev_close=prev_close)
            fill_gross = fee = slip = 0.0
            sell_shares = 0
            day_share = math.nan
            auc_share = math.nan
            if not reason and bar is not None:
                open_px = float(bar.open)
                open_post = float(bar.open_post)
                # 通过后复权与未复权价变化比值还原送转股后的可用整数股数（无送转时严格等于 pos.shares）
                adj_ratio = (open_post / pos.entry_post) / (open_px / pos.entry_open)
                effective_shares = max(1, int(round(pos.shares * adj_ratio)))
                exec_auc_amt = _verified_auction_amount(bar)
                if config.use_auction_capacity and exec_auc_amt is not None:
                    max_sell = exec_auc_amt * config.execution_auction_cap_rate
                    if max_sell >= effective_shares * open_px - 1e-6:
                        sell_shares = effective_shares
                    else:
                        max_int = int(max_sell // open_px)
                        if effective_shares < 100:
                            sell_shares = effective_shares if max_int >= effective_shares else 0
                        else:
                            sell_shares = (max_int // 100) * 100
                    if sell_shares <= 0:
                        reason = "auction_capacity_below_lot"
                else:
                    sell_shares = effective_shares
                if not reason:
                    fill_gross = sell_shares * open_px
                    slip_rate = _dynamic_slippage(
                        fill_gross,
                        exec_auc_amt,
                        base_rate=config.base_slippage_rate,
                        impact_coeff=config.impact_coeff,
                        use_auction_capacity=config.use_auction_capacity,
                    )
                    cost_info = realistic_trade_cost(
                        fill_gross,
                        is_sell=True,
                        trade_date=exec_day,
                        commission_rate=config.commission_rate,
                        min_commission=config.min_commission,
                        transfer_rate=config.transfer_rate,
                        slippage_rate=slip_rate,
                    )
                    fee = cost_info["commission"] + cost_info["transfer_fee"] + cost_info["stamp_tax"]
                    slip = cost_info["slippage"]
                    cash += fill_gross - fee - slip
                    gross_traded += fill_gross
                    day_costs += fee + slip
                    if sell_shares >= effective_shares:
                        del holdings[sid]
                    else:
                        rem_shares = effective_shares - sell_shares
                        pos.shares = rem_shares
                        pos.entry_open = open_px
                        pos.entry_post = open_post
                        pos.basis = rem_shares * open_px
                        pos.mark = pos.basis
                    day_amt = _finite_pos(getattr(bar, "amount_cny", None))
                    day_share = fill_gross / day_amt if day_amt else math.nan
                    auc_share = fill_gross / exec_auc_amt if exec_auc_amt else math.nan
            orders.append(
                {
                    "date": exec_day,
                    "signal_date": sig_day,
                    "security_id": sid,
                    "stock_code": pos.stock_code,
                    "side": "sell",
                    "rank": rank_map.get(sid),
                    "status": reason or "simulated",
                    "shares": sell_shares,
                    "gross": fill_gross,
                    "fee": fee,
                    "slippage": slip,
                    "day_amount_share": day_share,
                    "auction_amount_share": auc_share,
                }
            )

        # 2. 尝试买入（使用盘前已有现金，且受因果历史均额+实测竞价金额双约束）
        for sid in buys:
            sig = sig_lookup.get(sid)
            bar = exec_lookup.get(sid)
            code = str(getattr(sig, "stock_code", sid))
            prior_close = _finite_pos(getattr(bar, "prev_close", None)) or _finite_pos(getattr(sig, "close", None))
            buy_cap = math.floor(prior_close * config.buy_cap_multiple * 100.0 + 1e-8) / 100.0 if prior_close else None

            causal_cap = target_budget
            if config.use_auction_capacity and sig is not None:
                avg_day = _finite_pos(getattr(sig, "avg_amount_20d_cny", None))
                avg_auc_raw = getattr(sig, "avg_auction_20d_cny", None)
                avg_auc = None if (avg_auc_raw is None or pd.isna(avg_auc_raw)) else max(0.0, float(avg_auc_raw))
                if avg_day is None:
                    causal_cap = 0.0
                else:
                    causal_cap = min(
                        target_budget,
                        causal_capacity_limit(
                            avg_day,
                            avg_auc,
                            daily_cap_rate=config.daily_cap_rate,
                            auction_cap_rate=config.causal_auction_cap_rate,
                        ),
                    )
            planned_units = _lot_units(causal_cap, buy_cap or 0.0, code) if buy_cap else 0
            reason = (
                "insufficient_budget_or_causal_cap"
                if planned_units <= 0
                else _buy_block_reason(bar, buy_cap, config.use_auction_capacity, prev_close=prior_close)
            )

            fill_gross = fee = slip = 0.0
            filled_units = 0
            day_share = math.nan
            auc_share = math.nan
            if not reason and bar is not None:
                open_px = float(bar.open)
                exec_auc_amt = _verified_auction_amount(bar)
                units = planned_units
                if config.use_auction_capacity and exec_auc_amt is not None:
                    max_buy_amt = exec_auc_amt * config.execution_auction_cap_rate
                    max_units = _lot_units(max_buy_amt, open_px, code)
                    units = min(units, max_units)
                if units <= 0:
                    reason = "auction_capacity_below_lot"
                else:
                    fill_gross = units * open_px
                    slip_rate = _dynamic_slippage(
                        fill_gross,
                        exec_auc_amt,
                        base_rate=config.base_slippage_rate,
                        impact_coeff=config.impact_coeff,
                        use_auction_capacity=config.use_auction_capacity,
                    )
                    cost_info = realistic_trade_cost(
                        fill_gross,
                        is_sell=False,
                        trade_date=exec_day,
                        commission_rate=config.commission_rate,
                        min_commission=config.min_commission,
                        transfer_rate=config.transfer_rate,
                        slippage_rate=slip_rate,
                    )
                    fee = cost_info["commission"] + cost_info["transfer_fee"]
                    slip = cost_info["slippage"]
                    if fill_gross + fee + slip > cash + 1e-6:
                        reason = "insufficient_cash"
                        fill_gross = fee = slip = 0.0
                    else:
                        cash -= fill_gross + fee + slip
                        filled_units = units
                        holdings[sid] = _Position(
                            security_id=sid,
                            stock_code=str(bar.stock_code),
                            entry_date=exec_day,
                            entry_open=open_px,
                            entry_post=float(bar.open_post),
                            shares=units,
                            basis=fill_gross,
                            chain=str(bar.post_chain),
                            mark=fill_gross,
                            mark_date=exec_day,
                        )
                        gross_traded += fill_gross
                        day_costs += fee + slip
                        day_amt = _finite_pos(getattr(bar, "amount_cny", None))
                        day_share = fill_gross / day_amt if day_amt else math.nan
                        auc_share = fill_gross / exec_auc_amt if exec_auc_amt else math.nan
            orders.append(
                {
                    "date": exec_day,
                    "signal_date": sig_day,
                    "security_id": sid,
                    "stock_code": code,
                    "side": "buy",
                    "rank": rank_map.get(sid),
                    "status": reason or "simulated",
                    "shares": filled_units,
                    "gross": fill_gross,
                    "fee": fee,
                    "slippage": slip,
                    "day_amount_share": day_share,
                    "auction_amount_share": auc_share,
                }
            )

        # 3. 收盘估值与陈旧估值压力测试
        stale_val = 0.0
        for sid, pos in holdings.items():
            bar = exec_lookup.get(sid)
            if (
                bar is not None
                and str(bar.post_chain) == pos.chain
                and _finite_pos(getattr(bar, "close_post", None)) is not None
                and _is_explicit_false(getattr(bar, "is_suspended", True))
                and _is_explicit_false(getattr(bar, "identity_warning", True))
                and str(getattr(bar, "trade_status_native", "")) == "0"
            ):
                pos.mark = pos.basis * float(bar.close_post) / pos.entry_post
                pos.mark_date = exec_day
            if pos.mark_date < exec_day:
                stale_val += pos.mark
        equity = cash + sum(p.mark for p in holdings.values())
        nav_rows.append(
            {
                "date": exec_day,
                "cash": cash,
                "equity": equity,
                "stress_equity": max(0.0, equity - stale_val),
                "stale_value": stale_val,
                "positions": len(holdings),
                "gross_traded": gross_traded,
                "costs": day_costs,
            }
        )

    nav_df = pd.DataFrame(nav_rows)
    orders_df = pd.DataFrame(orders)
    summary = _summarize_run(config, nav_df, orders_df, mean_scored_candidates=float(np.mean(scored_counts)) if scored_counts else 0.0)
    return {"config": asdict(config), "summary": summary, "nav": nav_df, "orders": orders_df}


def _finite_pos(val: Any) -> float | None:
    if val is None or pd.isna(val):
        return None
    f = float(val)
    return f if math.isfinite(f) and f > 0 else None


def _is_explicit_false(val: Any) -> bool:
    if val is None or pd.isna(val):
        return False
    return bool(val) is False


def _is_explicit_true(val: Any) -> bool:
    if val is None or pd.isna(val):
        return False
    return bool(val) is True


def _verified_auction_amount(bar: Any) -> float | None:
    if bar is None:
        return None
    if not _is_explicit_true(getattr(bar, "auction_verified", False)):
        return None
    return _finite_pos(getattr(bar, "auction_amount_cny", None))


def _sell_block_reason(
    bar: Any,
    pos: _Position,
    use_auction_capacity: bool,
    *,
    prev_close: float | None = None,
) -> str | None:
    """严格仅使用 09:25 开盘时刻已知信息判定卖出是否受阻，严禁读取当日 high/low/close。"""
    if bar is None:
        return "missing_bar"
    if not _is_explicit_false(getattr(bar, "is_suspended", True)) or str(getattr(bar, "trade_status_native", "")) != "0":
        return "suspended"
    if not _is_explicit_false(getattr(bar, "identity_warning", True)):
        return "identity_warning"
    if str(getattr(bar, "post_chain", "")) != pos.chain:
        return "unverified_adjustment_boundary"
    open_px = _finite_pos(getattr(bar, "open", None))
    if open_px is None or _finite_pos(getattr(bar, "open_post", None)) is None:
        return "missing_open"
    is_st = _is_explicit_true(getattr(bar, "is_st", False))
    _, limit_down = _statutory_limits(prev_close, str(getattr(bar, "stock_code", pos.stock_code)), is_st)
    if limit_down is not None and open_px <= limit_down + 1e-6:
        return "open_limit_down"
    if use_auction_capacity and _verified_auction_amount(bar) is None:
        return "auction_unverified_or_no_trade"
    return None


def _buy_block_reason(
    bar: Any,
    buy_cap: float | None,
    use_auction_capacity: bool,
    *,
    prev_close: float | None = None,
) -> str | None:
    """严格仅使用 09:25 开盘时刻已知信息判定买入是否受阻，严禁读取当日 high/low/close。"""
    if bar is None:
        return "missing_bar"
    if not _is_explicit_false(getattr(bar, "is_suspended", True)) or str(getattr(bar, "trade_status_native", "")) != "0":
        return "suspended"
    if not _is_explicit_false(getattr(bar, "identity_warning", True)):
        return "identity_warning"
    open_px = _finite_pos(getattr(bar, "open", None))
    if open_px is None or _finite_pos(getattr(bar, "open_post", None)) is None:
        return "missing_open"
    if buy_cap is not None and open_px > buy_cap + 1e-8:
        return "buy_cap_exceeded"
    is_st = _is_explicit_true(getattr(bar, "is_st", False))
    limit_up, _ = _statutory_limits(prev_close, str(getattr(bar, "stock_code", "")), is_st)
    if limit_up is not None and open_px >= limit_up - 1e-6:
        return "open_limit_up"
    if use_auction_capacity and _verified_auction_amount(bar) is None:
        return "auction_unverified_or_no_trade"
    return None


def _summarize_run(
    config: PortfolioConfig,
    nav: pd.DataFrame,
    orders: pd.DataFrame,
    *,
    mean_scored_candidates: float = 0.0,
) -> dict[str, Any]:
    eq = np.r_[config.initial_cash, nav["equity"].to_numpy(dtype=float)]
    daily_rets = np.diff(eq) / eq[:-1]
    years = max(1 / 252, (pd.Timestamp(nav["date"].iloc[-1]) - pd.Timestamp(nav["date"].iloc[0])).days / 365.2425)
    net_ret = float(eq[-1] / config.initial_cash - 1.0)
    ann_ret = float((eq[-1] / config.initial_cash) ** (1.0 / years) - 1.0) if eq[-1] > 0 else -1.0
    drawdown = float((eq / np.maximum.accumulate(eq) - 1.0).min())
    vol = float(np.std(daily_rets, ddof=1) * math.sqrt(252)) if len(daily_rets) > 1 else 0.0
    sharpe = float(np.mean(daily_rets) / np.std(daily_rets, ddof=1) * math.sqrt(252)) if vol > 0 else 0.0

    fills = orders.loc[orders["status"] == "simulated"] if not orders.empty else pd.DataFrame()
    total_fills = int(len(fills))
    over_1pct = int(fills["day_amount_share"].gt(0.01).sum()) if total_fills else 0
    over_100pct = int(fills["day_amount_share"].gt(1.0).sum()) if total_fills else 0
    realism = classify_capacity_realism(
        total_fills=total_fills,
        fills_over_1pct_day=over_1pct,
        fills_over_100pct_day=over_100pct,
    )
    end_equity = float(nav["equity"].iloc[-1])
    end_stress = float(nav["stress_equity"].iloc[-1])
    avg_equity = float(nav["equity"].mean())
    gross_turnover = float(nav["gross_traded"].sum() / avg_equity) if avg_equity > 0 else 0.0
    return {
        "name": config.name,
        "label": config.label,
        "initial_cash": config.initial_cash,
        "start": str(nav["date"].iloc[0]),
        "end": str(nav["date"].iloc[-1]),
        "sessions": int(len(nav)),
        "net_return": round(net_ret, 6),
        "annualized_return": round(ann_ret, 6),
        "max_drawdown": round(drawdown, 6),
        "annualized_vol": round(vol, 6),
        "sharpe": round(sharpe, 4),
        "end_equity": round(end_equity, 2),
        "end_stress_equity": round(end_stress, 2),
        "stale_share_at_end": round(float(nav["stale_value"].iloc[-1]) / end_equity, 6) if end_equity > 0 else 0.0,
        "mean_cash_weight": round(float((nav["cash"] / nav["equity"]).mean()), 4),
        "mean_positions": round(float(nav["positions"].mean()), 2),
        "mean_scored_candidates": round(mean_scored_candidates, 1),
        "total_costs_cny": round(float(nav["costs"].sum()), 2),
        "gross_turnover_x": round(gross_turnover, 2),
        "total_orders": int(len(orders)),
        "filled_orders": total_fills,
        "blocked_orders": int(len(orders) - total_fills),
        "fills_over_1pct_day": over_1pct,
        "fills_over_100pct_day": over_100pct,
        "capacity_realism": realism,
    }


def load_real_study_panel(
    settings: Settings | None = None,
    *,
    start_month: str = "2021-01",
    end_month: str = "2026-10",
    inputs: dict[str, Any] | None = None,
) -> pd.DataFrame:
    """Build the panel from dated, hash-checked research inputs."""
    resolved = load_settings() if settings is None else settings
    reader = PublicationReader(resolved)
    if inputs is None:
        inputs, _ = capture_inputs(resolved, start_month, end_month, persist=False)
    if inputs["kind"] != "capacity_research_inputs_v1":
        raise ValueError("容量研究输入版本不兼容")
    market_manifest = reader.json(inputs["market"])
    months = inputs["months"]
    calendar_days, first_observation = listing_evidence(reader, market_manifest, months[-1])
    first_day = f"{months[0]}-01"

    parts: list[pd.DataFrame] = []
    market_cols = (
        "security_id",
        "stock_code",
        "trade_date",
        "entry_candidate",
        "is_st",
        "is_suspended",
        "identity_warning",
        "units_verified",
        "trade_status_native",
        "open",
        "high",
        "low",
        "close",
        "amount_cny",
        "open_post",
        "close_post",
        "post_chain",
        "mom_20",
        "realized_vol_20",
        "amount_ratio_5_20",
    )
    for month in months:
        m_df = read_pinned_parquet(reader.file(market_manifest["months"][month]["data"]), columns=market_cols)
        m_df["trade_date"] = pd.to_datetime(m_df["trade_date"]).dt.strftime("%Y-%m-%d")

        l_df = read_pinned_parquet(
            reader.file(inputs["labels"][month]),
            columns=("security_id", "trade_date", "label_open_post_20", "label_open_post_valid_20"),
        )
        l_df["trade_date"] = pd.to_datetime(l_df["trade_date"]).dt.strftime("%Y-%m-%d")
        l_df["label_open_post_20"] = l_df["label_open_post_20"].where(l_df["label_open_post_valid_20"].eq(True))

        finance = inputs["finance"][month]
        if "data" in finance:
            f_df = read_pinned_parquet(reader.file(finance["data"]), columns=FINANCE_COLUMNS)
        else:
            f_df = read_financial(resolved, month=month, version="target_recovery_v1")[FINANCE_COLUMNS]
        f_df["trade_date"] = pd.to_datetime(f_df["trade_date"]).dt.strftime("%Y-%m-%d")
        keys = ["trade_date", "security_id"]
        merged = m_df.merge(l_df, on=keys, how="left", validate="one_to_one")
        merged = merged.merge(f_df, on=keys, how="left", validate="one_to_one")
        day_refs = {day: ref for day, ref in inputs["auction"].items() if day[:7] == month}
        auction = read_pinned_auction_capacity(resolved, day_refs)
        merged = merged.merge(auction, on=keys, how="left", validate="one_to_one")
        for col in ("trade_date", "security_id", "stock_code", "post_chain", "trade_status_native"):
            merged[col] = merged[col].astype("category")
        parts.append(merged)

    panel = pd.concat(parts, ignore_index=True)
    parts.clear()
    # Grouping and date comparisons must also work for a single monthly partition.
    for col in ("trade_date", "security_id"):
        panel[col] = panel[col].astype(object)
    panel["auction_verified"] = panel["auction_verified"].eq(True)
    panel = panel.sort_values(["security_id", "trade_date"], kind="mergesort").reset_index(drop=True)

    # 严格因果滚动统计（仅使用 <= t 日信息，使用 Cython 原生 rolling 避免 Python lambda 开销）
    grp = panel.groupby("security_id", sort=False)
    panel["listed_sessions"] = listed_sessions(panel, calendar_days, first_observation)
    panel["prev_close"] = grp["close"].shift(1)
    panel["open_to_prev_close"] = panel["open"] / panel["prev_close"] - 1.0
    panel["avg_amount_20d_cny"] = (
        grp["amount_cny"].rolling(20, min_periods=20).mean().reset_index(level=0, drop=True)
    )
    panel["_verified_auc"] = panel["auction_amount_cny"].where(panel["auction_verified"])
    panel["avg_auction_20d_cny"] = (
        panel.groupby("security_id", sort=False)["_verified_auc"]
        .rolling(20, min_periods=5)
        .mean()
        .reset_index(level=0, drop=True)
    )
    panel = panel.drop(columns=["_verified_auc"])

    # 统一正向因子定义
    panel["low_amount"] = -np.log(panel["avg_amount_20d_cny"].where(panel["avg_amount_20d_cny"] > 0))
    panel["rev_mom_20"] = -pd.to_numeric(panel["mom_20"], errors="coerce")
    panel["low_vol_20"] = -pd.to_numeric(panel["realized_vol_20"], errors="coerce")
    panel["low_amt_ratio"] = -pd.to_numeric(panel["amount_ratio_5_20"], errors="coerce")
    panel["ep"] = pd.to_numeric(panel["parent_earnings_yield_ttm"], errors="coerce")
    panel["bp"] = pd.to_numeric(panel["ordinary_book_to_vendor_market_cap"], errors="coerce")
    panel["roe"] = pd.to_numeric(panel["parent_roe_ttm"], errors="coerce")

    # 沿用原比较窗口，首月为滚动均额预热；上市时间从固定历史证据独立计算。
    warmup_cutoff = f"{months[1]}-01" if len(months) > 1 else first_day
    panel = panel.loc[panel["trade_date"] >= warmup_cutoff].reset_index(drop=True)
    panel = add_neutralized_composite_score(panel)
    return panel


def run_capacity_study(
    settings: Settings | None = None,
    *,
    start_month: str = "2021-01",
    end_month: str = "2026-10",
    publish: bool = False,
    inputs_sha: str | None = None,
    initial_cash: float = 100_000,
) -> dict[str, Any]:
    """用版本固定的数据做同资金、同持股数对照，并可发布为独立报告。"""
    resolved = load_settings() if settings is None else settings
    if not math.isfinite(initial_cash) or initial_cash <= 0:
        raise ValueError("初始本金须为正的有限金额")
    if inputs_sha:
        inputs_ref = pinned_inputs_ref(inputs_sha)
        inputs = PublicationReader(resolved).json(inputs_ref)
        validate_frozen_inputs(inputs)
    else:
        inputs, inputs_ref = capture_inputs(resolved, start_month, end_month, persist=publish)
    panel = load_real_study_panel(resolved, inputs=inputs)
    window_label = f"{panel['trade_date'].min()}..{panel['trade_date'].max()}"

    ledger_path = resolved.reports / STUDY_KIND / "trial_ledger.jsonl"
    ledger = TrialLedger(ledger_path) if publish else None
    factor_rows = evaluate_factors(panel, ledger=ledger, window_label=window_label,
                                   input_sha256=inputs_ref["sha256"] if inputs_ref else None)

    configs = [
        PortfolioConfig(
            name="low_amount_top4_unconstrained",
            label="低成交金额 Top4（无竞价容量/无流动性底线，旧式纯报价对照）",
            score_col="low_amount",
            max_positions=4,
            hold_rank_buffer=4,
            rebalance_interval=1,
            min_avg_amount_20d_cny=None,
            min_listed_sessions=0,
            use_auction_capacity=False,
        ),
        PortfolioConfig(
            name="low_amount_top4_auction_cap",
            label="低成交金额 Top4（接入实测开盘竞价容量 + 动态冲击滑点）",
            score_col="low_amount",
            max_positions=4,
            hold_rank_buffer=4,
            rebalance_interval=1,
            min_avg_amount_20d_cny=None,
            min_listed_sessions=0,
            use_auction_capacity=True,
        ),
        PortfolioConfig(
            name="size_neutral_combo_top30_auction_cap",
            label="市值中性化五因子 Top30（日均额≥3000万 + 60名缓冲 + 实测竞价容量）",
            score_col="size_neutral_combo",
            max_positions=30,
            hold_rank_buffer=60,
            rebalance_interval=5,
            min_avg_amount_20d_cny=30_000_000.0,
            min_listed_sessions=60,
            use_auction_capacity=True,
        ),
        PortfolioConfig(
            name="size_neutral_combo_top50_auction_cap",
            label="市值中性化五因子 Top50（日均额≥3000万 + 100名缓冲 + 实测竞价容量）",
            score_col="size_neutral_combo",
            max_positions=50,
            hold_rank_buffer=100,
            rebalance_interval=5,
            min_avg_amount_20d_cny=30_000_000.0,
            min_listed_sessions=60,
            use_auction_capacity=True,
        ),
        PortfolioConfig(
            name="identity_hash_top30_auction_cap",
            label="无信号身份哈希基准 Top30（同有效评分交集 + 60名缓冲 + 实测竞价容量）",
            score_col="identity_hash_score",
            score_mask_col="size_neutral_combo",
            max_positions=30,
            hold_rank_buffer=60,
            rebalance_interval=5,
            min_avg_amount_20d_cny=30_000_000.0,
            min_listed_sessions=60,
            use_auction_capacity=True,
        ),
        PortfolioConfig(
            name="identity_hash_top50_auction_cap",
            label="无信号身份哈希基准 Top50（同有效评分交集 + 100名缓冲 + 实测竞价容量）",
            score_col="identity_hash_score",
            score_mask_col="size_neutral_combo",
            max_positions=50,
            hold_rank_buffer=100,
            rebalance_interval=5,
            min_avg_amount_20d_cny=30_000_000.0,
            min_listed_sessions=60,
            use_auction_capacity=True,
        ),
    ]

    # The first six accounts preserve the original account identifiers and initial capital.
    # Give the small-capital study its own paired baselines and its own NAV series.
    if initial_cash != 1_000_000:
        configs += [replace(cfg, initial_cash=initial_cash, name=cfg.name + "_small",
                            label=f"{initial_cash:,.0f} 元 · {cfg.label}") for cfg in configs]
    portfolios: list[dict[str, Any]] = []
    nav_curves: dict[str, list[dict[str, Any]]] = {}
    for cfg in configs:
        res = simulate_capacity_portfolio(panel, cfg)
        portfolios.append(res["summary"])
        nav_df = res["nav"]
        nav_curves[cfg.name] = [
            {
                "date": str(r.date),
                "nav": round(float(r.equity) / cfg.initial_cash, 5),
                "stress_nav": round(float(r.stress_equity) / cfg.initial_cash, 5),
            }
            for r in nav_df.itertuples(index=False)
        ]

    by_name = {p["name"]: p for p in portfolios}
    comparisons = []
    for suffix in (["", "_small"] if initial_cash != 1_000_000 else [""]):
        for n in (30, 50):
            strategy = by_name[f"size_neutral_combo_top{n}_auction_cap{suffix}"]
            benchmark = by_name[f"identity_hash_top{n}_auction_cap{suffix}"]
            comparisons.append({"positions": n, "initial_cash": strategy["initial_cash"],
                                "strategy_net_return": strategy["net_return"],
                                "benchmark_net_return": benchmark["net_return"],
                                "excess_return": round(strategy["net_return"] - benchmark["net_return"], 6)})
    report: dict[str, Any] = {
        "kind": STUDY_KIND,
        "registry_version": 1,
        "research_ready": False,
        "inputs": inputs_ref,
        "implementation": LOADED_CODE,
        "runtime": {"python": platform.python_version(), "duckdb": duckdb.__version__,
                    "pandas": pd.__version__, "numpy": np.__version__},
        "configurations": [asdict(cfg) for cfg in configs],
        "comparisons": comparisons,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "window": window_label,
        "rows_evaluated": int(len(panel)),
        "auction_verified_rows": int(panel["auction_verified"].sum()),
        "factors": factor_rows,
        "portfolios": portfolios,
        "nav_curves": nav_curves,
        "notes": (
            "本区间（2021-2026-10）为已多次观察的开发探索集，不作独立盲测宣称；"
            "开盘竞价仅采信 verification_status='verified' 行（status='no_trade' 按 0 计入历史竞价均额并在撮合时拦单），"
            "开盘撮合严禁读取当日盘中/收盘价格。"
        ),
    }

    if publish:
        report["source_archive"] = write_object(resolved, resolved.reports / STUDY_KIND / "code", LOADED_SOURCES)
        ref = write_object(resolved, resolved.reports / STUDY_KIND / "releases", report)
        PublicationReader(resolved).json(ref)
        from .experiments.catalog import accept
        from .infra.locking import exclusive_file_lock
        with exclusive_file_lock(resolved.reports / STUDY_KIND / "publish.lock",timeout=30):
            accept(resolved,"capacity",ref["sha256"],ref)
            update_pointer(resolved.reports / STUDY_KIND / "current.json", ref)
        report["publication"] = ref
    return report


def latest_capacity_study(settings: Settings | None = None) -> dict[str, Any] | None:
    """只读加载最新已发布的容量感知中性化组合研究报告。"""
    resolved = load_settings() if settings is None else settings
    pointer = resolved.reports / STUDY_KIND / "current.json"
    if not pointer.is_file():
        return None
    ref = json.loads(pointer.read_bytes())
    doc = PublicationReader(resolved).json(ref)
    if doc.get("kind") != STUDY_KIND:
        raise ValueError("capacity_study_manifest_mismatch")
    if doc.get("registry_version"):
        from .experiments.catalog import accepted, verify_capacity_source
        if accepted(resolved, "capacity", ref["sha256"]) != ref:
            raise ValueError("容量研究尚未正式发布")
        verify_capacity_source(PublicationReader(resolved), doc)
    doc["publication"] = ref
    return doc
