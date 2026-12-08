"""Regression cases for orders decided before observing the trading session."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd


class SmallCapitalReturns(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The neighbouring script files are CLI implementations, not a production package.
        import importlib.util
        base = Path(__file__).resolve().parents[1] / "research" / "small_capital_returns"
        old = {key: sys.modules.get(key) for key in ("common", "portfolio", "simulate", "basket", "reversal", "prepare")}
        try:
            for key in old:
                spec = importlib.util.spec_from_file_location(key, base / (key + ".py"))
                mod = importlib.util.module_from_spec(spec)
                sys.modules[key] = mod
                spec.loader.exec_module(mod)
                setattr(cls, "port" if key == "portfolio" else key, mod)
        finally:
            for key, val in old.items():
                if val is None:
                    sys.modules.pop(key, None)
                else:
                    sys.modules[key] = val

    def test_daily_lower_bound_is_below_actual_strict_volume(self):
        prices = np.array([9., 9.8, 10., 10.4, 11.])
        shares = np.array([1_000, 2_600, 3_400, 2_000, 1_000])
        for buy in (False, True):
            for gate in (8., 9., 9.6, 10., 10.5, 11., 12.):
                input_arrays = [np.array([x]) for x in (9., 11., shares.sum(), prices @ shares, gate)]
                modeled = self.port.volume_at_cross(*input_arrays, buy)[0]
                actual = shares[prices < gate if buy else prices > gate].sum()
                self.assertGreaterEqual(modeled, 0)
                self.assertLessEqual(modeled, actual)

    def test_opening_print_cannot_be_counted_twice(self):
        f = pd.DataFrame([dict(security_id="600001.SH", mark_ok=True, is_st=False, high=10., low=10., close=10.,
                               pre_close=10., limit_up=11., limit_down=9., volume_shares=100_000., amount_cny=1e6,
                               auction_price=10., auction_volume_shares=80_000., auction_amount_cny=800_000.)])
        bar = next(iter(self.port.venue(f, None).values()))
        order = self.port.Intent("600001.SH", True, 2000, 10., 10.10)
        for mode, expected in (("day", (800, 200)), ("auction", (800, 0)), ("minute", (800, 0))):
            acc = self.port.Account("a", "quiet", mode, 100000)
            self.assertEqual(acc.match(order, bar)[:2], expected)
        changed = self.port.Intent("600001.SH", True, 2000, 9., 10.10)
        self.assertEqual(acc.match(changed, bar)[:2], (0, 0))

    def test_minute_time_boundaries_and_whole_lots(self):
        day = "2025-12-01"
        times = ["09:31", "09:32", "09:33", "11:30", "13:00", "13:01", "14:56", "14:57"]
        volumes = np.array([1e6, 24000., 8000., 10000., 1e6, 10000., 10000., 1e6])
        bars = pd.DataFrame(dict(security_id="id", bar_time=pd.to_datetime([day + " " + t for t in times]),
                                 high=10., low=10., volume_shares=volumes, amount_cny=volumes * 10))
        native = pd.DataFrame([dict(security_id="id", stock_code="600001.SH", pre_close=10., limit_up=11., limit_down=9.)])
        reader = SimpleNamespace(json=lambda ref: {"files": {"plain": "test"}}, file=lambda ref: ref)
        with patch.object(self.prepare.data_api, "read_pinned_parquet", return_value=bars):
            result = self.prepare.minute_caps(reader, day, "test", native).iloc[0]
        self.assertEqual(result.buy_base, 500)
        self.assertEqual(result.buy_stress, 100)
        self.assertEqual(result.sell_base, 500)

    def test_ten_stock_basket_spreads_initial_orders_and_retains_buffer(self):
        ids = [f"s{x:03d}" for x in range(1, 1001)]
        frame = pd.DataFrame(dict(security_id=ids, eligible=True, avg_amount_20d_cny=np.arange(1, 1001)*1e6))
        watch = self.basket.rank_basket(frame, "basket")[0]
        buckets = {min(9, (int(sid[1:]) - 11) // 9) for sid in watch.entries[:10]}
        self.assertEqual(len(buckets), 10)
        self.assertTrue(set(watch.entries) <= watch.keep)
        acc = self.basket.basket_accounts("recent")[0]
        for name in ("s135", "s151"):
            acc.hold[name] = self.port.Position(100, 10., 1, 1)
        prev = {sid: SimpleNamespace(close=10., avg_amount_20d_cny=50e6, eligible=True) for sid in ids}
        plan = acc.plan(prev, watch, True, False)
        self.assertEqual([o.sid for o in plan if not o.buy], ["s151"])
        self.assertFalse(any(o.sid == "s135" for o in plan))

    def test_trend_and_reverse_share_universe_and_opposite_scores(self):
        x = pd.DataFrame(dict(security_id=list("abcd"), eligible=True, avg_amount_20d_cny=[40e6, 15e6, 30e6, 90e6],
                              r120=[.3, .1, -.5, np.nan], r20=[.03, .02, .06, 0.]))
        m = self.port.score_and_controls(x, "momentum")[0]
        r = self.reversal.reversal_score(x, "rev100")
        pd.testing.assert_series_equal(m, -r)

    def test_only_previous_cash_slots_and_liquidity_are_budgeted(self):
        acc = self.port.Account("a", "quiet", "day", 100_000)
        prev = {sid: SimpleNamespace(close=10., avg_amount_20d_cny=100e6, eligible=True) for sid in "abcdef"}
        prev["a"].avg_amount_20d_cny = 5e5
        plan = acc.plan(prev, tuple("abcde"), True, False)
        self.assertEqual([o.sid for o in plan], list("bcde"))
        self.assertLessEqual(sum(o.qty * o.limit * 1.001 + 5 for o in plan), acc.cash)
        acc.cash = 100.
        acc.hold = {sid: self.port.Position(1000, 10., 0, 0) for sid in "bcde"}
        plan = acc.plan(prev, ("f",), True, False)
        self.assertEqual(len(plan), 4)
        self.assertTrue(all(not o.buy for o in plan))
        self.assertTrue(all(pos.exiting for pos in acc.hold.values()))
        self.assertTrue(all(not o.buy for o in acc.plan(prev, tuple("bcdef"), True, False)))

    def test_fees_apply_once_per_parent_order_and_split_reference_is_skipped(self):
        acc = self.port.Account("a", "quiet", "day", 10_000)
        prev = {"x": SimpleNamespace(close=10., avg_amount_20d_cny=1e8, eligible=True)}
        bar = SimpleNamespace(mark_ok=True, is_st=False, close=10., pre_close=10., limit_up=11., limit_down=9.,
                              auction_price=10., auction_volume_shares=10_000, day_buy_base=200, day_sell_base=200)
        acc.step("2024-11-01", 1, prev, {"x": bar}, ("x",), True, False, False)
        self.assertEqual(acc.hold["x"].qty, 200)
        self.assertEqual(acc.orders[0][7:9], (100, 100))
        self.assertAlmostEqual(acc.orders[0][10], 5 + acc.orders[0][9] * .00001)
        bar.pre_close, bar.close = 9., 9.
        acc.step("2024-11-04", 2, prev, {"x": bar}, (), True, True, True)
        self.assertEqual(acc.orders[-1][-1], "reference_changed")
        self.assertEqual(acc.actions, 1)
        self.assertEqual(acc.hold["x"].qty, 200)
        self.assertAlmostEqual(acc.omitted, 200.)
        self.assertAlmostEqual(acc.nav[-1][3] - acc.nav[-1][2], 1800.)
