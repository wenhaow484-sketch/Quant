"""合成测试：验证市值中性化因子检验、开盘竞价容量约束撮合与动态冲击滑点。"""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import numpy as np
import pandas as pd

from quant_core.capacity_portfolio import (
    PortfolioConfig,
    add_neutralized_composite_score,
    evaluate_factors,
    latest_capacity_study,
    simulate_capacity_portfolio,
)
from quant_core.market_factor_store import update_pointer, write_object
from quant_core.research_stats import TrialLedger


def _synthetic_panel(n_days: int = 25, n_stocks: int = 40) -> pd.DataFrame:
    rng = np.random.default_rng(2026)
    days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-01-02", periods=n_days)]
    rows = []
    # 给每只股票分配差异显著的市值与竞价金额
    sizes = np.linspace(19.5, 24.5, n_stocks)
    for d_idx, day in enumerate(days):
        for s_idx in range(n_stocks):
            sid = f"S{s_idx:03d}"
            code = f"600{s_idx:03d}.SH"
            px = 10.0 * (1.0 + 0.002 * d_idx + 0.0005 * (s_idx % 7))
            # 极小盘股日均成交额很低、开盘竞价只有 2 万元
            daily_amt = 2_000_000.0 if s_idx < 4 else 60_000_000.0 + s_idx * 1_500_000.0
            auc_amt = 20_000.0 if s_idx < 4 else 2_500_000.0
            alpha_sig = float(rng.normal(0.0, 1.0))
            # 构造由纯市值驱动的收益分量 + 独立 alpha 分量
            fwd_ret = -0.015 * (sizes[s_idx] - 22.0) + 0.02 * alpha_sig + float(rng.normal(0.0, 0.01))
            rows.append(
                {
                    "security_id": sid,
                    "stock_code": code,
                    "trade_date": day,
                    "entry_candidate": True,
                    "is_st": False,
                    "is_suspended": False,
                    "identity_warning": False,
                    "units_verified": True,
                    "trade_status_native": "0",
                    "open": px,
                    "high": px * 1.02,
                    "low": px * 0.98,
                    "close": px * 1.005,
                    "open_post": px,
                    "close_post": px * 1.005,
                    "post_chain": "c1",
                    "amount_cny": daily_amt,
                    "avg_amount_20d_cny": daily_amt,
                    "auction_amount_cny": auc_amt,
                    "auction_verified": True,
                    "avg_auction_20d_cny": auc_amt,
                    "listed_sessions": 120,
                    "open_to_prev_close": 0.002,
                    "vendor_log_market_cap": float(sizes[s_idx]),
                    "low_amount": -float(np.log(daily_amt)),
                    "rev_mom_20": alpha_sig,
                    "low_vol_20": 0.5 * alpha_sig + float(rng.normal(0.0, 0.5)),
                    "low_amt_ratio": 0.4 * alpha_sig + float(rng.normal(0.0, 0.5)),
                    "ep": 0.3 * alpha_sig + float(rng.normal(0.0, 0.5)),
                    "bp": 0.3 * alpha_sig + float(rng.normal(0.0, 0.5)),
                    "roe": float(rng.normal(0.0, 1.0)),
                    "label_open_post_20": fwd_ret,
                }
            )
    return add_neutralized_composite_score(pd.DataFrame(rows))


class CapacityPortfolioTests(unittest.TestCase):
    def test_neutralization_separates_true_alpha_from_size_proxy(self):
        panel = _synthetic_panel(n_days=25, n_stocks=40)
        with TemporaryDirectory() as tmp:
            ledger = TrialLedger(Path(tmp) / "trials.jsonl")
            rows = evaluate_factors(panel, min_avg_amount_20d_cny=None, horizon=5, ledger=ledger)
            by_name = {r["factor"]: r for r in rows}
            # 独立 alpha 信号 rev_mom_20 中性化后依然强显著
            self.assertGreater(by_name["rev_mom_20"]["neutral_rank_ic"], 0.3)
            self.assertGreater(by_name["rev_mom_20"]["neutral_nw_t"], 5.0)
            self.assertTrue(by_name["rev_mom_20"]["passes_strict_neutral_gate"])
            # 账本记录了全部 7 项尝试
            self.assertEqual(len(ledger.load_all()), 7)

    def test_auction_capacity_caps_illiquid_top4_and_keeps_liquid_top30_tradable(self):
        panel = _synthetic_panel(n_days=15, n_stocks=40)
        unconstrained = simulate_capacity_portfolio(
            panel,
            PortfolioConfig(
                name="u4",
                label="u4",
                score_col="low_amount",
                max_positions=4,
                hold_rank_buffer=4,
                rebalance_interval=1,
                min_avg_amount_20d_cny=None,
                use_auction_capacity=False,
            ),
        )
        constrained = simulate_capacity_portfolio(
            panel,
            PortfolioConfig(
                name="c4",
                label="c4",
                score_col="low_amount",
                max_positions=4,
                hold_rank_buffer=4,
                rebalance_interval=1,
                min_avg_amount_20d_cny=None,
                use_auction_capacity=True,
            ),
        )
        liquid30 = simulate_capacity_portfolio(
            panel,
            PortfolioConfig(
                name="l30",
                label="l30",
                score_col="size_neutral_combo",
                max_positions=30,
                hold_rank_buffer=35,
                rebalance_interval=5,
                min_avg_amount_20d_cny=30_000_000.0,
                use_auction_capacity=True,
            ),
        )
        # 微盘 Top4 接入 2 万元竞价上限后，每票只能买极少资金，现金占比远高于无约束版
        self.assertGreater(constrained["summary"]["mean_cash_weight"], unconstrained["summary"]["mean_cash_weight"] + 0.5)
        self.assertEqual(unconstrained["summary"]["capacity_realism"], "UNTRADABLE_QUOTE_ONLY")
        # 流动性 >= 3000 万的 Top30 全部处于常规可交易成交占比内
        self.assertEqual(liquid30["summary"]["capacity_realism"], "TRADABLE")
        self.assertEqual(liquid30["summary"]["fills_over_100pct_day"], 0)
        self.assertEqual(liquid30["summary"]["fills_over_1pct_day"], 0)

    def test_latest_capacity_study_pointer_roundtrip(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            s = SimpleNamespace(warehouse=root, reports=root / "reports")
            doc = {"kind": "capacity_portfolio_study_v1", "window": "2025", "factors": [], "portfolios": []}
            ref = write_object(s, s.reports / "capacity_portfolio_study_v1" / "releases", doc)
            update_pointer(s.reports / "capacity_portfolio_study_v1" / "current.json", ref)
            loaded = latest_capacity_study(s)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["window"], "2025")


if __name__ == "__main__":
    unittest.main()
