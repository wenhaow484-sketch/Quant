import importlib
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace

import numpy as np
import pandas as pd


class StockTrendStudyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        before = sys.path.copy()
        names = (
            "sources",
            "signals",
            "common",
            "prepare",
            "portfolio",
            "basket",
            "simulate",
            "rotation",
            "run",
            "iteration",
            "moving_averages",
        )
        existing = {n: sys.modules.pop(n, None) for n in names}
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research" / "trend_and_factors"))
            cls.src = importlib.import_module("sources")
            cls.sig = importlib.import_module("signals")
            cls.port = importlib.import_module("portfolio")
            cls.rot = importlib.import_module("rotation")
            cls.it = importlib.import_module("iteration")
            cls.ma = importlib.import_module("moving_averages")
        finally:
            sys.path[:] = before
            for name, mod in existing.items():
                if mod is not None:
                    sys.modules[name] = mod
                else:
                    sys.modules.pop(name, None)

    def test_board_identity_includes_renamed_chinext_and_excludes_star_and_etfs(self):
        f = pd.DataFrame(
            {
                "stock_code": [
                    "300001.SZ",
                    "301001.SZ",
                    "302132.SZ",
                    "688001.SH",
                    "159915.SZ",
                    "300001.SH",
                    "830001.BJ",
                ]
            }
        )
        self.assertEqual(self.src.growth(f).stock_code.tolist(), list(f.stock_code.iloc[:3]))

    def test_individual_channel_omits_today_from_high_and_rewarms_after_halt(self):
        series = [0.0] * 55 + [0.05, -0.10, np.nan] + [0.001] * 55 + [0.02]

        def replay(values):
            signal = self.sig.StockChannel()
            return [bool(signal.update(np.array(["a"]), np.array([r]), i)[0]) for i, r in enumerate(values)]

        state = replay(series)
        self.assertFalse(any(state[:55]))
        self.assertTrue(state[55])
        self.assertFalse(state[56])
        self.assertFalse(any(state[57:-1]))
        self.assertTrue(state[-1])
        self.assertEqual(state[:56], replay(series[:56]))

    def test_breadth_has_separate_entry_exit_and_checks_only_at_week_end(self):
        market = self.sig.Market()
        f = pd.DataFrame({"security_id": range(100), "eligible": True, "r120": 1.0})

        def update(count, weekly):
            f["r120"] = np.where(f.security_id < count, 1.0, -1.0)
            market.update(f, np.zeros(len(f)), weekly)
            return market.breadth

        self.assertFalse(update(50, True))
        self.assertTrue(update(55, True))
        self.assertTrue(update(50, True))
        self.assertTrue(update(40, False))
        self.assertFalse(update(45, True))

    def test_market_return_uses_only_prior_universe_and_missing_is_zero(self):
        m = self.sig.Market()
        ids = np.arange(30)
        f = pd.DataFrame(dict(security_id=ids, eligible=ids < 25, r120=0.0))
        m.update(f, np.zeros(30), False)
        returns = np.zeros(30)
        returns[0] = 0.1
        returns[1] = np.nan
        returns[-1] = 0.5
        f["eligible"] = True
        m.update(f, returns, False)
        self.assertAlmostEqual(m.level, 1 + 0.1 / 25)

    def test_off_signal_keeps_locked_inventory_and_never_funds_other_buys(self):
        a = self.sig.Equities("both", "long", "channel", "day", 100000)
        a.in_market = False
        a.hold["300001.SZ"] = self.port.Position(100, 10.0, 0, 0)
        prev = {
            c: SimpleNamespace(close=10.0, avg_amount_20d_cny=5e7, eligible=True, trend=True)
            for c in ("300001.SZ", "600001.SH")
        }
        w = self.sig.Watch.make(self.sig.Band(tuple(prev), frozenset(prev)))
        plan = a.plan(prev, w, False, False)
        self.assertEqual([(x.sid, x.buy) for x in plan], [("300001.SZ", False)])
        a.step("2024-10-08", 1, prev, {}, w, False, False, False)
        self.assertEqual(a.hold["300001.SZ"].qty, 100)
        self.assertTrue(a.hold["300001.SZ"].exiting)

    def test_rank_bins_preserve_buffer_and_deterministic_order(self):
        ids = [f"s{x:03}" for x in range(1000)]
        b = self.sig.ranked_band(ids)
        self.assertEqual(len(b.entries), 100)
        self.assertEqual(len(b.keep), 200)
        self.assertEqual([int(x[1:]) // 10 for x in b.entries[:10]], list(range(10)))
        self.assertTrue(set(b.entries) <= b.keep)

    def test_board_leader_uses_120_completed_intervals_and_deterministic_tie(self):
        a = [1.0] * 121
        b = [1.0] * 121
        self.assertIsNone(self.rot.winner({"main": a, "gem": b[:-1]}))
        self.assertEqual(self.rot.winner({"main": a, "gem": b}), "main")
        self.assertEqual(self.rot.winner({"main": a, "gem": b[:-1] + [1.1]}), "gem")

    def test_split_capital_reaches_two_five_slot_whole_lot_accounts(self):
        grp = next(
            g
            for g in self.rot.books("recent")
            if g[0][1].rule == "split" and len(g) == 2 and g[0][1].principal == 15000
        )
        self.assertEqual([n for n, a in grp], ["main", "gem"])
        self.assertEqual(sum(a.cash for n, a in grp), 30000)
        self.assertEqual([a.slots for n, a in grp], [5, 5])
        self.assertEqual(grp[0][1].label, grp[1][1].label)

    def test_contraction_uses_five_disjoint_blocks_before_the_recent_twenty(self):
        ids = pd.Index(["a", "b"])
        amounts = np.r_[np.arange(1, 101), np.repeat(10.0, 20)]
        rolling = pd.Series(amounts).rolling(20).mean()
        hist = [pd.Series([v, v], index=ids) for v in rolling.iloc[-101:]]
        hist[40].loc["b"] = np.nan
        ratio = self.it.contraction(hist, ids)
        self.assertAlmostEqual(ratio["a"], 10 / 50.5)
        self.assertTrue(pd.isna(ratio["b"]))
        self.assertTrue(self.it.contraction(hist[:-1], ids).isna().all())

    def test_iteration_combined_ranks_within_bucket_and_drops_missing_values(self):
        f = pd.DataFrame(
            {
                "bucket": [0, 0, 0, 1, 1],
                "ep": [1.0, 3.0, -1.0, 0.01, 0.02],
                "bp": [1.0, 1.0, 1.0, 1.0, 1.0],
                "contraction": [2.0, 1.0, 0.4, np.nan, 5.0],
            },
            index=list("abcde"),
        )
        score = self.it.score_candidates(f, "mix").score
        self.assertEqual(score.to_dict(), {"a": 0.5, "b": 1.0, "e": 1.0})

    def test_pause_prevents_new_buys_but_keeps_existing_in_band_holdings(self):
        acc = self.sig.Equities("both", "recent", "split_pause", "minute", 15000)
        acc.slots = 5
        acc.hold["held"] = self.port.Position(100, 10.0, 0, 0)
        prior = {
            s: SimpleNamespace(close=10.0, avg_amount_20d_cny=2e7, eligible=True) for s in ("held", "new")
        }
        pause = self.sig.Watch.make(self.sig.Band((), frozenset({"held"})))
        self.assertEqual(acc.plan(prior, pause, True, False), [])
        out = self.sig.Watch.make(self.sig.Band((), frozenset()))
        self.assertEqual([(x.sid, x.buy) for x in acc.plan(prior, out, True, False)], [("held", False)])
        self.assertFalse(self.it.next_gate(pd.Series([1.0] * 9 + [-1.0] * 11), True))
        self.assertTrue(self.it.next_gate(pd.Series([1.0] * 11 + [-1.0] * 9), False))

    def test_workbench_snapshot_rejects_an_unverified_total(self):
        import json
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from quant_core.stock_trend_snapshot import read_stock_trend_snapshot, trend_snapshot_digest

        with TemporaryDirectory() as tmp:
            file = Path(tmp) / "snap.json"
            data = {"format": 1, "value": 100}
            digest = trend_snapshot_digest(data)
            with patch("quant_core.stock_trend_snapshot.trend_snapshot_path", return_value=file):
                self.assertIsNone(read_stock_trend_snapshot())
                file.write_text(json.dumps({"data": data, "sha256": digest}), encoding="utf-8")
                self.assertEqual(read_stock_trend_snapshot(), data)
                data["value"] = 200
                file.write_text(json.dumps({"data": data, "sha256": digest}), encoding="utf-8")
                with self.assertRaises(ValueError):
                    read_stock_trend_snapshot()

    def test_board_ma_excludes_new_constituents_and_resets_across_data_gap(self):
        market = self.ma.BoardAverages()
        ids = list(range(21))
        changes = pd.Series(0.001, index=ids)
        market.update(ids[:20], changes)
        changes.loc[20] = 0.50
        market.update(ids, changes)
        self.assertAlmostEqual(market.levels[-1], 1.001)
        for _ in range(198):
            market.update(ids, changes)
        market.decide(changes)
        self.assertTrue(market.cross)
        self.assertFalse(market.above200)
        market.update(ids, changes)
        self.assertFalse(market.above200)
        market.decide(changes)
        self.assertTrue(market.above200)
        changes.iloc[:3] = np.nan
        market.update(ids, changes)
        self.assertEqual(len(market.levels), 0)
        self.assertFalse(market.above200 or market.cross)

    def test_stock_mean_uses_contiguous_economic_closes_and_same_day_ex_rights_reference(self):
        df = pd.DataFrame(
            dict(
                security_id=["a", "b", "halt"],
                close=[51, 50, 20],
                pre_close=[50, 50, 20],
                mark_ok=[True, True, False],
                volume_shares=[1000, 1000, 0],
                amount_cny=[50000, 50000, 0],
            )
        )
        current = self.ma.economic_returns(df)
        self.assertAlmostEqual(current["a"], 0.02)
        self.assertEqual(current["b"], 0.0)
        self.assertTrue(pd.isna(current["halt"]))
        returns = [pd.Series(0.0, index=df.security_id) for _ in range(59)]
        self.assertTrue(self.ma.stock_distance(returns).empty)
        returns[10].loc["b"] = np.nan
        distance = self.ma.stock_distance([*returns, current])
        self.assertEqual(list(distance.index), ["a"])
        self.assertAlmostEqual(distance["a"], 1.02 / ((59 + 1.02) / 60) - 1)

    def test_pause_and_exit_choose_different_actions_and_keep_stock_filter(self):
        market = self.ma.BoardAverages()
        market.breadth = True
        watches = {key: key for key in ("split", "shrink", "stock", "paused", "stock_paused")}
        for rule, expected in {
            "ma200_pause": ("paused", False),
            "ma200_exit": ("split", True),
            "cross_exit": ("split", True),
            "stock60": ("stock", False),
            "stock60_ma200": ("stock_paused", False),
            "shrink_breadth_ma200": ("paused", False),
            "shrink_pause": ("shrink", False),
        }.items():
            self.assertEqual(self.ma.selection(rule, watches, market), expected)
        market.above200 = True
        self.assertEqual(self.ma.selection("ma200_exit", watches, market), ("split", False))
        self.assertEqual(self.ma.selection("shrink_breadth_ma200", watches, market), ("shrink", False))
        market.breadth = False
        self.assertEqual(self.ma.selection("shrink_breadth_ma200", watches, market), ("paused", False))

    def test_stock_ma_rolls_down_the_existing_list_and_keeps_only_positive_scores(self):
        ids = list(range(200))
        side = pd.DataFrame(
            dict(security_id=ids, eligible=True, avg_amount_20d_cny=np.arange(1, 201), ep=1.0, bp=1.0)
        )
        scores = pd.Series([0.0, -0.01, 0.02, 0.03, 0.04], index=[3, 4, 5, 6, 26])
        watches = self.ma.monthly_selection(side, [], scores)
        original = watches["split"].band
        filtered = watches["stock"].band
        self.assertEqual(filtered.entries, tuple(s for s in original.entries if s in (5, 6, 26)))
        self.assertEqual(filtered.keep, frozenset((5, 6, 26)))
        self.assertEqual(watches["stock_paused"].band.keep, filtered.keep)
