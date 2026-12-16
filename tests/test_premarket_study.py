import contextlib
import io
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import numpy as np
import pandas as pd

from quant_core import premarket_clock as clock, premarket_ranks as rank, premarket_study as study
from quant_core.infra.publication import write_object
from scripts import premarket_study as command


class StrategyEntryTest(TestCase):
    def setUp(self):
        self.days = list(pd.bdate_range("2026-09-01", periods=11).strftime("%Y-%m-%d"))
        self.target = "2026-09-16"
        self.cutoff = clock.cutoff(self.target)
        self.frames = {}
        for i, day in enumerate(self.days):
            raw = pd.DataFrame({"stock_code": ["600003.SH", "000001.SZ", "300001.SZ", "688001.SH",
                                               "000002.SZ", "600002.SH", "300005.SZ", "600004.SH"],
                                "trade_date": pd.Timestamp(day),
                                "close": [10., 10., 10. + i, 12., 15., 14., 13., 11.],
                                "pre_close": [10., 10., 9. + i, 12., 15., 14., 13., 11.]})
            for name in ("in_trade_list", "entry_candidate", "units_verified"):
                raw[name] = True
            for name in ("is_st", "is_suspended", "identity_warning"):
                raw[name] = False
            raw["amount_cny"] = rank.LIQUIDITY
            for key in rank.TIMES:
                raw[key] = day + "T17:00:00+08:00"
            raw.loc[4, "is_st"] = True
            raw.loc[5, "is_suspended"] = True
            raw.loc[6, "amount_cny"] = rank.LIQUIDITY - 1
            raw.loc[7, "identity_warning"] = True
            self.raw = raw
            self.frames[day] = rank.prepare(day, raw)

    def evaluate(self):
        return rank.rank_window(self.days, self.frames, self.target, self.cutoff).set_index("stock_code")

    def test_all_methods_all_candidates_and_ties(self):
        result = self.evaluate()
        self.assertEqual(len(result), 8)
        self.assertTrue(result.eligible.sum() == 3)
        self.assertEqual(result.loc["688001.SH", "reason"], "outside_board")
        self.assertEqual(result.loc["300005.SZ", "reason"], "below_liquidity_floor")
        self.assertEqual(result.loc["000001.SZ", "lower_volatility_rank"], 1)
        self.assertEqual(result.loc["300001.SZ", "momentum_rank"], 1)
        self.assertAlmostEqual(result.loc["300001.SZ", "short_reversal"], 1 - 20/17)
        for k in rank.METHODS:
            self.assertEqual(sorted(result[k+"_rank"].dropna().tolist()), [1, 2, 3])
            self.assertTrue(result.loc[~result.eligible, k].isna().all())

    def test_no_price_bridge_or_silent_missing_data(self):
        self.frames[self.days[1]] = self.frames[self.days[1]].drop("600003.SH")
        self.frames[self.days[5]].loc["300001.SZ", "pre_close"] = 13.99
        self.frames[self.days[6]].loc["000001.SZ", "amount_cny"] = np.nan
        data = self.evaluate()
        self.assertFalse(data.eligible.any())
        self.assertEqual(data.loc["600003.SH", "reason"], "incomplete_history")
        self.assertEqual(data.loc["300001.SZ", "reason"], "reference_break")
        self.assertEqual(data.loc["000001.SZ", "reason"], "amount_incomplete")

    def test_history_preserved_and_time_is_exclusive(self):
        raw = self.raw.copy()
        raw.loc[0, "st_observed_at"] = self.target + "T01:15:00Z"
        raw.loc[1, "st_observed_at"] = None
        self.frames[self.days[-1]] = rank.prepare(self.days[-1], raw)
        data = self.evaluate()
        self.assertTrue(data.loc["600003.SH", "eligible"])
        self.assertFalse(data.loc["600003.SH", "clock_complete_and_timely"])
        self.assertFalse(data.loc["000001.SZ", "clock_complete_and_timely"])
        self.assertEqual(study._count(data, self.days[-1], self.target, {})["prior_receipts_timely"], 1)

    def test_unseen_future_inputs_cannot_change_an_earlier_score(self):
        original = self.evaluate()
        self.frames[self.target] = self.frames[self.days[-1]].copy()
        self.frames[self.target]["close"] = 10000.
        pd.testing.assert_frame_equal(original, self.evaluate())
        with self.assertRaises(ValueError):
            rank.rank_window(self.days[::-1], self.frames, self.target, self.cutoff)
        with self.assertRaises(ValueError):
            rank.rank_window(self.days, self.frames, self.days[-1], self.cutoff)

    def test_malformed_or_ambiguous_evidence_is_rejected(self):
        with self.assertRaises(ValueError):
            rank.prepare(self.days[-1], pd.concat([self.raw, self.raw.iloc[:1]]))
        with self.assertRaises(ValueError):
            rank.prepare(self.days[0], self.raw)
        with self.assertRaises(ValueError):
            rank.prepare(self.days[-1], self.raw.assign(st_observed_at="2026-09-15 15:05"))
        with self.assertRaises(ValueError):
            rank.prepare(self.days[-1], self.raw.assign(is_st="False"))

    def test_revised_prior_inputs_and_late_daily_audits(self):
        day = self.days[-1]
        prior = dict(as_of=day, days={d: {"data": d} for d in self.days},
                     published_at=day+"T20:00+08:00")
        audit = dict(daily_release="r", day=day, finished=day+"T20:35+08:00",
                     days={d: {"daily": {"ref": d, "ok": True}} for d in self.days})

        def timing(original, check):
            return study._timing(prior, self.days, self.cutoff, [("r", original)], [("a", check)])

        self.assertEqual(timing(prior, audit)["daily_checks"], ["a"])
        self.assertFalse(timing(prior, audit | {"finished": self.cutoff.isoformat()})["daily_checks"])
        self.assertFalse(timing(prior, audit | {"daily_release": "other"})["daily_checks"])
        revised = prior | {"days": prior["days"] | {self.days[0]: {"data": "late"}}}
        self.assertFalse(timing(revised, audit)["releases"])

    def test_no_implicit_write_or_malformed_pins(self):
        with contextlib.redirect_stderr(io.StringIO()):
            for argv in (["status", "--write"], ["audit"], ["audit", "--reg", "x"], ["register", "--w"]):
                with self.assertRaises(SystemExit):
                    command.main(argv)
        for value in ("../unsafe", "abc", "A"*64):
            with self.assertRaises(ValueError):
                study._ref("registrations", value)
        self.assertEqual(rank.policy()["validation"]["require_base_and_stress_drawdown_at_most"], 0.10)

    def test_write_repeat_and_tamper_are_separate_from_admission(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            settings = SimpleNamespace(warehouse=root, reports=root/"reports")
            base = settings.reports / study.KIND
            self.assertIsNone(study.status(settings))
            self.assertFalse(base.exists())
            reg = dict(kind=study.KIND, target=self.target, registered_at="2026-09-16T07:38+08:00", **study.FLAGS)
            ref = write_object(settings, base/"registrations", reg)
            frame = self.evaluate().reset_index()
            day = study._count(frame, self.days[-1], self.target, {})
            summary = dict(through=day["day"], latest=day, signals=1, rows=len(frame), candidates=3,
                           orders=0, **study.FLAGS)
            with patch.object(study, "_fixed"), patch.object(
                    study, "_compute", return_value=(frame, [day], summary, {})):
                study.audit(settings, ref["sha256"])
                self.assertFalse((base/"current.json").exists())
                result = study.audit(settings, ref["sha256"], write=True)
                self.assertEqual(result, study.audit(settings, ref["sha256"], write=True))
                self.assertEqual(result, study.status(settings))
                self.assertFalse(result["summary"]["executable"])
                (root/result["receipt"]["path"]).write_bytes(b"{}")
                with self.assertRaises(ValueError):
                    study.status(settings)
