"""高信任因子研究统计与防过拟合护栏工具箱。

在不改动已冻结 `market_formula.py` 字节哈希的前提下，提供：
1. AST 经济口径静态检查（阻断复权价 × 未复权股数混算、未复权价格跨日比较）；
2. 横截面 OLS 市值/风格/行业中性化（缺失暴露保留 NaN，绝不静默填 0）；
3. 重叠持有期 IC 的 Newey-West（Bartlett HAC）自相关稳健 t 统计量；
4. Benjamini-Hochberg FDR 多重检验校正；
5. 因果开盘容量上限、不可交易报价警示判定与含过户费/历史分段印花税的实盘成本计算；
6. 追加式不可变试验账本（TrialLedger），防止可选停时与抽屉偏差。
"""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .infra.locking import exclusive_file_lock
from .infra.hashing import fingerprint
from .market_formula import Formula, WINDOWS, compile_formula

UNADJUSTED_PRICES = frozenset({"open", "high", "low", "close"})
ADJUSTED_PRICES = frozenset({"open_post", "close_post"})
UNADJUSTED_SHARES = frozenset({"volume_shares"})
STAMP_REDUCTION_DATE = date(2023, 8, 28)


class FormulaEconomicsError(ValueError):
    """量价公式违反基本经济与复权单位一致性（如复权价与未复权股数相乘）。"""


def validate_economic_formula(expression: str) -> Formula:
    """在 compile_formula 的基础上追加经济单位与除权一致性检查。

    拦截两类高频隐蔽缺陷：
    1. 后复权价格（open_post/close_post）与未复权股数（volume_shares）直接乘除组合；
    2. 未复权价格（open/high/low/close）进入跨日时序窗口（lag/rolling_*）且未在当日内消除绝对价格尺度。
    """
    compiled = compile_formula(expression)

    def inspect(node: ast.AST, *, in_window: bool) -> tuple[bool, bool, bool]:
        """返回 (含后复权价, 含未复权股数, 含未消除绝对尺度的未复权价)。"""
        if isinstance(node, ast.Name):
            name = node.id
            has_post = name in ADJUSTED_PRICES
            has_shares = name in UNADJUSTED_SHARES
            raw_price = name in UNADJUSTED_PRICES
            if in_window and raw_price:
                raise FormulaEconomicsError(
                    f"未复权价格 `{name}` 不可直接进入跨日窗口函数（送转/除权会制造虚假跳变），请改用后复权价或当日内无量纲比率"
                )
            return has_post, has_shares, raw_price
        if isinstance(node, ast.Constant):
            return False, False, False
        if isinstance(node, ast.UnaryOp):
            return inspect(node.operand, in_window=in_window)
        if isinstance(node, ast.BinOp):
            lp, ls, lr = inspect(node.left, in_window=in_window)
            rp, rs, rr = inspect(node.right, in_window=in_window)
            if isinstance(node.op, (ast.Mult, ast.Div)):
                if (lp and rs) or (rp and ls):
                    raise FormulaEconomicsError(
                        "禁止将后复权价格（open_post/close_post）与未复权股数（volume_shares）乘除混算，请改用成交额 amount_cny"
                    )
                if isinstance(node.op, ast.Div) and lr and rr:
                    # 当日内未复权价格之比（如 (high-low)/open、close/open）在同日内已消去除权尺度
                    return lp or rp, ls or rs, False
            return lp or rp, ls or rs, lr or rr
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            func_name = node.func.id
            if func_name in WINDOWS:
                has_post, has_shares, raw_price = inspect(node.args[0], in_window=False)
                if raw_price:
                    raise FormulaEconomicsError(
                        f"窗口函数 `{func_name}` 的输入仍含未消除尺度的未复权价格，送转除权会导致时序失真"
                    )
                return has_post, has_shares, False
            return inspect(node.args[0], in_window=in_window)
        return False, False, False

    _, _, root_raw_price = inspect(compiled.tree, in_window=False)
    if root_raw_price:
        raise FormulaEconomicsError("表达式最终结果直接依赖未复权名义股价（受送转拆股影响），请使用无量纲比率或后复权收益")
    return compiled


def neutralize_cross_section(
    values: pd.Series,
    exposures: pd.DataFrame,
    *,
    min_obs: int = 20,
) -> pd.Series:
    """对单日横截面因子执行 OLS 风格/市值/行业正交化，返回残差序列。

    重要防错：凡目标因子或任一暴露项缺失/非有限的证券，结果严格保留 NaN（绝不 fillna(0) 污染残差）。
    """
    if len(values) != len(exposures):
        raise ValueError("values 与 exposures 行数不一致")
    y = pd.to_numeric(values, errors="coerce").to_numpy(dtype=float)
    x_df = exposures.apply(pd.to_numeric, errors="coerce")
    x_mat = x_df.to_numpy(dtype=float)
    if x_mat.ndim == 1:
        x_mat = x_mat.reshape(-1, 1)
    valid = np.isfinite(y) & np.all(np.isfinite(x_mat), axis=1)
    out = np.full(len(values), np.nan, dtype=float)
    if int(valid.sum()) < max(min_obs, x_mat.shape[1] + 2):
        return pd.Series(out, index=values.index, name=values.name)
    design = np.column_stack([np.ones(int(valid.sum()), dtype=float), x_mat[valid]])
    coef, *_ = np.linalg.lstsq(design, y[valid], rcond=None)
    out[valid] = y[valid] - design @ coef
    return pd.Series(out, index=values.index, name=values.name)


@dataclass(frozen=True)
class NeweyWestResult:
    mean: float
    se: float
    t_stat: float
    p_value_two_sided: float
    n_obs: int
    lag: int


def newey_west_tstat(series: Sequence[float] | pd.Series, *, lag: int = 20) -> NeweyWestResult:
    """计算时间序列均值的 Newey-West（Bartlett 核）自相关稳健 t 统计量。

    用于 H 日重叠持有期收益的逐日 IC 序列（推荐 lag >= H），避免普通 t 检验严重高估显著性。
    """
    if lag < 0:
        raise ValueError("lag 必须为非负整数")
    arr = np.asarray(series, dtype=float)
    arr = arr[np.isfinite(arr)]
    n = int(arr.size)
    if n < 3:
        return NeweyWestResult(math.nan, math.nan, math.nan, math.nan, n, lag)
    mean = float(arr.mean())
    centered = arr - mean
    gamma0 = float(np.dot(centered, centered)) / n
    effective_lag = min(lag, n - 1)
    long_run_var = gamma0
    for ell in range(1, effective_lag + 1):
        weight = 1.0 - ell / (effective_lag + 1.0)
        gamma_l = float(np.dot(centered[ell:], centered[:-ell])) / n
        long_run_var += 2.0 * weight * gamma_l
    long_run_var = max(long_run_var, 0.0)
    se = math.sqrt(long_run_var / n) if long_run_var > 0 else 0.0
    if se == 0.0:
        t_stat = 0.0 if mean == 0.0 else math.copysign(math.inf, mean)
        p_val = 1.0 if mean == 0.0 else 0.0
    else:
        t_stat = mean / se
        # 大样本正态近似双侧 p 值（避免额外强依赖 scipy）
        p_val = math.erfc(abs(t_stat) / math.sqrt(2.0))
    return NeweyWestResult(mean=mean, se=se, t_stat=t_stat, p_value_two_sided=p_val, n_obs=n, lag=effective_lag)


def benjamini_hochberg_fdr(pvalues: Mapping[str, float]) -> dict[str, float]:
    """Benjamini-Hochberg FDR 多重检验校正，返回各假设对应的调整后 q-value。"""
    if not pvalues:
        return {}
    cleaned: list[tuple[str, float]] = []
    for key, val in pvalues.items():
        if not isinstance(val, (int, float)) or isinstance(val, bool) or not 0.0 <= float(val) <= 1.0:
            raise ValueError(f"假设 {key} 的 p 值非法: {val}")
        cleaned.append((key, float(val)))
    cleaned.sort(key=lambda item: item[1])
    m = len(cleaned)
    adjusted = [0.0] * m
    running_min = 1.0
    for idx in range(m - 1, -1, -1):
        rank = idx + 1
        q = min(running_min, cleaned[idx][1] * m / rank)
        running_min = q
        adjusted[idx] = min(1.0, q)
    return {cleaned[i][0]: adjusted[i] for i in range(m)}


def causal_capacity_limit(
    avg_daily_amount_20d: float,
    avg_auction_amount_20d: float | None = None,
    *,
    daily_cap_rate: float = 0.01,
    auction_cap_rate: float = 0.15,
) -> float:
    """基于信号日收盘前已可得的历史均额计算单笔因果成交金额上限（元）。"""
    if not (math.isfinite(avg_daily_amount_20d) and avg_daily_amount_20d >= 0):
        raise ValueError("avg_daily_amount_20d 必须为非负有限数")
    if not (0 < daily_cap_rate <= 1 and 0 < auction_cap_rate <= 1):
        raise ValueError("参与率上限必须位于 (0, 1]")
    limit = avg_daily_amount_20d * daily_cap_rate
    if avg_auction_amount_20d is not None:
        if not (math.isfinite(avg_auction_amount_20d) and avg_auction_amount_20d >= 0):
            raise ValueError("avg_auction_amount_20d 必须为非负有限数")
        limit = min(limit, avg_auction_amount_20d * auction_cap_rate)
    return float(limit)


def classify_capacity_realism(
    *,
    total_fills: int,
    fills_over_1pct_day: int,
    fills_over_100pct_day: int,
) -> str:
    """判定回测账本的可交易容量等级，防止物理不可成交的纯报价曲线冒充实盘策略。"""
    if total_fills <= 0:
        return "NO_FILLS"
    if fills_over_100pct_day > 0 or (fills_over_1pct_day / total_fills) >= 0.25:
        return "UNTRADABLE_QUOTE_ONLY"
    if (fills_over_1pct_day / total_fills) >= 0.05:
        return "CAPACITY_CONSTRAINED"
    return "TRADABLE"


def realistic_trade_cost(
    gross: float,
    *,
    is_sell: bool,
    trade_date: str | date,
    commission_rate: float = 0.0001,
    min_commission: float = 5.0,
    transfer_rate: float = 0.00001,
    slippage_rate: float = 0.001,
) -> dict[str, float]:
    """计算贴近 A 股实盘的单笔交易费用与滑点（含 2023-08-28 印花税分段与双向过户费）。"""
    if not math.isfinite(gross) or gross <= 0:
        raise ValueError("成交金额 gross 必须为正数")
    day = date.fromisoformat(trade_date) if isinstance(trade_date, str) else trade_date
    stamp_rate = 0.0005 if day >= STAMP_REDUCTION_DATE else 0.001
    commission = max(min_commission, gross * commission_rate)
    transfer = gross * transfer_rate
    stamp = gross * stamp_rate if is_sell else 0.0
    slippage = gross * slippage_rate
    return {
        "commission": commission,
        "transfer_fee": transfer,
        "stamp_tax": stamp,
        "slippage": slippage,
        "total_cost": commission + transfer + stamp + slippage,
    }


class TrialLedger:
    """追加式不可变假设试验账本，持续累计同一开发集上的测试次数 M 以支持多重检验校正。"""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def record(
        self,
        *,
        hypothesis_id: str,
        window: str,
        horizon: int,
        nw_tstat: float,
        p_value: float,
        admitted: bool,
        notes: str = "",
        trial_id: str | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "trial_id": trial_id or f"{hypothesis_id}:h{int(horizon)}:{window}",
            "hypothesis_id": hypothesis_id,
            "window": window,
            "horizon": int(horizon),
            "nw_tstat": float(nw_tstat),
            "p_value": float(p_value),
            "admitted": bool(admitted),
            "notes": notes,
        }
        if not 0 <= entry["p_value"] <= 1:
            raise ValueError("试验的 p 值必须位于 0 到 1 之间")
        with exclusive_file_lock(self.path.with_suffix(".lock"), timeout=10.0):
            existing = self.load_all(window=window)
            for previous in existing:
                if previous.get("trial_id") == entry["trial_id"]:
                    self._consistent(previous, entry)
                    return previous
            self._append([entry])
        return entry

    @staticmethod
    def _consistent(old, new):
        fields = ("hypothesis_id", "horizon", "window", "p_value", "nw_tstat", "protocol")
        if any(old.get(key) != new.get(key) for key in fields):
            raise ValueError("同一试验编号出现不同的检验结果或参数，请核对来源")

    def _append(self, entries):
        data = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"
                       for row in entries)
        if data:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(data)

    @staticmethod
    def _unique(entries):
        result: dict[str, dict] = {}
        for idx, entry in enumerate(entries):
            key = entry.get("trial_id") or f"{idx}:{entry['hypothesis_id']}:h{entry['horizon']}"
            if key in result:
                TrialLedger._consistent(result[key], entry)
            result[key] = entry
        return result

    @staticmethod
    def _adjust(entries):
        pvals = {key: float(row["p_value"]) for key, row in entries.items()
                 if row.get("p_value") is not None and math.isfinite(float(row["p_value"]))}
        return benjamini_hochberg_fdr(pvals), len(pvals)

    def neutralized_batch(self, *, window, horizon, protocol, results):
        """Lock the family from historical read to decision. Retain inconclusive attempts without inventing p."""
        with exclusive_file_lock(self.path.with_suffix(".lock"), timeout=10.0):
            all_rows = self._unique(self.load_all(window=window))
            pending = []
            ids = {}
            for name, (sign, stats) in results.items():
                inputs = dict(protocol, factor=name, direction=sign, window=window, horizon=horizon)
                key = ids[name] = "neutralized:v2:" + fingerprint(inputs)
                valid = math.isfinite(stats.p_value_two_sided) and math.isfinite(stats.t_stat)
                row = dict(trial_id=key, hypothesis_id="neutralized:" + name, window=window, horizon=horizon,
                           recorded_at=datetime.now(timezone.utc).isoformat(), protocol=inputs,
                           nw_tstat=stats.t_stat if valid else None, p_value=stats.p_value_two_sided if valid else None,
                           status="evaluated" if valid else "insufficient", days=stats.n_obs)
                if key in all_rows:
                    self._consistent(all_rows[key], row)
                else:
                    all_rows[key] = row
                    pending.append(row)
            q_values, m = self._adjust(all_rows)
            for row in pending:
                q = q_values.get(row["trial_id"])
                stats = results[row["protocol"]["factor"]][1]
                row.update(admitted=bool(q is not None and q < .05 and stats.t_stat >= 3 and stats.mean > 0),
                           cumulative_q_at_registration=q, cumulative_m_at_registration=m)
            self._append(pending)
            return ids, q_values, m

    def load_all(self, *, window: str | None = None) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        entries = [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines() if line.strip()]
        if window is not None:
            return [item for item in entries if item.get("window") == window]
        return entries

    def cumulative_fdr(self, *, window: str) -> dict[str, float]:
        # Keep the original display keys for callers while counting each immutable trial once.
        unique = self._unique(self.load_all(window=window))
        qvals, _ = self._adjust(unique)
        return {f"{idx}:{row['hypothesis_id']}:h{row['horizon']}": qvals[key]
                for idx,(key,row) in enumerate(unique.items()) if key in qvals}

    def cumulative_fdr_by_trial(self, *, window: str) -> tuple[dict[str, float], int]:
        """按 trial_id 去重（固定输入复算复用同一 trial_id，新假设记新编号）后返回累计 BH-FDR 与分母 M。"""
        return self._adjust(self._unique(self.load_all(window=window)))
