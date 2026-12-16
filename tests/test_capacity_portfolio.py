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

    def test_trial_identity_covers_inputs_universe_and_label_and_counts_repeats_once(self):
        panel = _synthetic_panel(n_days=25, n_stocks=40)
        with TemporaryDirectory() as tmp:
            ledger = TrialLedger(Path(tmp) / "trials.jsonl")
            def evaluate(data=panel, age=60, label="label_open_post_20"):
                return evaluate_factors(data, ledger=ledger, min_avg_amount_20d_cny=None,
                                        min_listed_sessions=age, label_col=label)
            first = evaluate()
            self.assertEqual(evaluate(panel.copy()), first)
            self.assertEqual(len(ledger.load_all()), 7)
            self.assertNotEqual(evaluate(age=59)[0]["trial_id"],first[0]["trial_id"])
            self.assertNotEqual(evaluate(panel.assign(other=panel.label_open_post_20),label="other")[0]["trial_id"],
                                first[0]["trial_id"])
            revised = panel.copy()
            revised.loc[0,"ep"] += 1
            self.assertNotEqual(evaluate(revised)[0]["trial_id"], first[0]["trial_id"])
            self.assertEqual(len(ledger.load_all()), 28)
            incomplete = evaluate(panel.drop(columns="ep"))
            ep = next(r for r in incomplete if r["factor"]=="ep")
            self.assertFalse(ep["passes_strict_neutral_gate"])
            missing = next(r for r in ledger.load_all() if r["trial_id"]==ep["trial_id"])
            self.assertEqual(missing["status"], "insufficient")
            self.assertIsNone(missing["p_value"])
            with self.assertRaisesRegex(ValueError, "试验编号"):
                ledger.record(hypothesis_id="ep",window=missing["window"],trial_id=ep["trial_id"],
                              horizon=20,nw_tstat=10,p_value=.001,admitted=True)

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

    def test_opening_sell_is_invariant_to_afternoon_high_low_close(self):
        """复现并根治未来函数漏洞：固定开盘时刻信息，无论如何改变当天午后 high/low/close，开盘卖单结果完全一致。"""
        base_rows = [
            # Day 1: 信号买入 S1
            dict(
                trade_date="2025-05-06",
                security_id="S1",
                stock_code="600001.SH",
                entry_candidate=True,
                is_st=False,
                is_suspended=False,
                identity_warning=False,
                units_verified=True,
                trade_status_native="0",
                listed_sessions=120,
                open=10.0,
                high=10.2,
                low=9.9,
                close=10.0,
                prev_close=10.0,
                open_post=10.0,
                close_post=10.0,
                post_chain="c1",
                amount_cny=50_000_000.0,
                avg_amount_20d_cny=50_000_000.0,
                auction_amount_cny=2_000_000.0,
                auction_verified=True,
                avg_auction_20d_cny=2_000_000.0,
                sig_score=10.0,
            ),
            # Day 2: 执行买入 S1（开盘 10 元），且当日收盘信号变为极低（触发次日卖出）
            dict(
                trade_date="2025-05-07",
                security_id="S1",
                stock_code="600001.SH",
                entry_candidate=True,
                is_st=False,
                is_suspended=False,
                identity_warning=False,
                units_verified=True,
                trade_status_native="0",
                listed_sessions=121,
                open=10.0,
                high=10.1,
                low=9.9,
                close=10.0,
                prev_close=10.0,
                open_post=10.0,
                close_post=10.0,
                post_chain="c1",
                amount_cny=50_000_000.0,
                avg_amount_20d_cny=50_000_000.0,
                auction_amount_cny=2_000_000.0,
                auction_verified=True,
                avg_auction_20d_cny=2_000_000.0,
                sig_score=float("nan"),  # 退出排名池触发次日卖出
            ),
            # Day 3: 开盘 9.0 元（相对昨收 10.0 触及 -10% 跌停），竞价 200 万
            dict(
                trade_date="2025-05-08",
                security_id="S1",
                stock_code="600001.SH",
                entry_candidate=True,
                is_st=False,
                is_suspended=False,
                identity_warning=False,
                units_verified=True,
                trade_status_native="0",
                listed_sessions=122,
                open=9.0,
                high=9.0,
                low=9.0,
                close=9.0,
                prev_close=10.0,
                open_post=9.0,
                close_post=9.0,
                post_chain="c1",
                amount_cny=50_000_000.0,
                avg_amount_20d_cny=50_000_000.0,
                auction_amount_cny=2_000_000.0,
                auction_verified=True,
                avg_auction_20d_cny=2_000_000.0,
                sig_score=float("nan"),
            ),
        ]
        cfg = PortfolioConfig(
            name="inv",
            label="inv",
            score_col="sig_score",
            max_positions=1,
            hold_rank_buffer=1,
            rebalance_interval=1,
            initial_cash=100_000.0,
            min_avg_amount_20d_cny=None,
            use_auction_capacity=True,
        )
        df_locked = pd.DataFrame(base_rows)
        df_opened = df_locked.copy()
        # 仅修改卖出日午后才可见的最高价与收盘价（模拟盘中撬板）
        df_opened.loc[2, "high"] = 10.0
        df_opened.loc[2, "close"] = 9.8
        df_opened.loc[2, "close_post"] = 9.8

        res_locked = simulate_capacity_portfolio(df_locked, cfg)
        res_opened = simulate_capacity_portfolio(df_opened, cfg)
        sell_locked = res_locked["orders"].loc[res_locked["orders"]["side"] == "sell"].iloc[0]
        sell_opened = res_opened["orders"].loc[res_opened["orders"]["side"] == "sell"].iloc[0]

        self.assertEqual(sell_locked["status"], "open_limit_down")
        self.assertEqual(sell_opened["status"], "open_limit_down")
        self.assertEqual(float(sell_locked["gross"]), 0.0)
        self.assertEqual(float(sell_opened["gross"]), 0.0)
        self.assertEqual(int(sell_locked["shares"]), 0)
        self.assertEqual(int(sell_opened["shares"]), 0)

    def test_partial_sell_uses_integer_lots_and_month_end_handles_short_months(self):
        from quant_core.capacity_portfolio import _month_end_day

        self.assertEqual(_month_end_day("2026-09"), "2026-09-30")
        self.assertEqual(_month_end_day("2024-02"), "2024-02-29")
        self.assertEqual(_month_end_day("2025-02"), "2025-02-28")

        # 买入 1000 股（10 元 = 10,000 元），卖出日竞价上限 = 5,005 * 20% = 1,001 元 -> 必须按整手卖 100 股（1,000 元），不能出现 100.1 股
        rows = [
            dict(
                trade_date="2025-05-06",
                security_id="S1",
                stock_code="600001.SH",
                entry_candidate=True,
                is_st=False,
                is_suspended=False,
                identity_warning=False,
                units_verified=True,
                trade_status_native="0",
                listed_sessions=120,
                open=10.0,
                close=10.0,
                prev_close=10.0,
                open_post=10.0,
                close_post=10.0,
                post_chain="c1",
                amount_cny=50_000_000.0,
                avg_amount_20d_cny=50_000_000.0,
                auction_amount_cny=1_000_000.0,
                auction_verified=True,
                avg_auction_20d_cny=1_000_000.0,
                sig_score=10.0,
            ),
            dict(
                trade_date="2025-05-07",
                security_id="S1",
                stock_code="600001.SH",
                entry_candidate=True,
                is_st=False,
                is_suspended=False,
                identity_warning=False,
                units_verified=True,
                trade_status_native="0",
                listed_sessions=121,
                open=10.0,
                close=10.0,
                prev_close=10.0,
                open_post=10.0,
                close_post=10.0,
                post_chain="c1",
                amount_cny=50_000_000.0,
                avg_amount_20d_cny=50_000_000.0,
                auction_amount_cny=1_000_000.0,
                auction_verified=True,
                avg_auction_20d_cny=1_000_000.0,
                sig_score=float("nan"),
            ),
            dict(
                trade_date="2025-05-08",
                security_id="S1",
                stock_code="600001.SH",
                entry_candidate=True,
                is_st=False,
                is_suspended=False,
                identity_warning=False,
                units_verified=True,
                trade_status_native="0",
                listed_sessions=122,
                open=10.0,
                close=10.0,
                prev_close=10.0,
                open_post=10.0,
                close_post=10.0,
                post_chain="c1",
                amount_cny=50_000_000.0,
                avg_amount_20d_cny=50_000_000.0,
                auction_amount_cny=5_005.0,  # 20% = 1,001 元
                auction_verified=True,
                avg_auction_20d_cny=5_005.0,
                sig_score=float("nan"),
            ),
        ]
        cfg = PortfolioConfig(
            name="int_lot",
            label="int_lot",
            score_col="sig_score",
            max_positions=1,
            hold_rank_buffer=1,
            rebalance_interval=1,
            initial_cash=11_000.0,
            min_avg_amount_20d_cny=None,
            use_auction_capacity=True,
        )
        res = simulate_capacity_portfolio(pd.DataFrame(rows), cfg)
        sell = res["orders"].loc[res["orders"]["side"] == "sell"].iloc[0]
        self.assertEqual(sell["status"], "simulated")
        self.assertEqual(int(sell["shares"]), 100)
        self.assertAlmostEqual(float(sell["gross"]), 1000.0, places=6)


if __name__ == "__main__":
    unittest.main()
