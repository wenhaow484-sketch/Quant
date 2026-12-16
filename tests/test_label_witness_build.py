"""复用 Q-018 的合成交易窗口，验证晚到证据只能改变独立历史评价。"""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pandas as pd

import test_mature_label_bridge as original_tests
from quant_core import label_witness_build as build, label_witness as task
from quant_core.infra.publication import PublicationReader


class WitnessBuildTests(unittest.TestCase):
    def setUp(self):
        f = original_tests.MatureLabelTests()
        f.setUp()
        f.daily["high"] = f.daily["close"]
        f.daily["low"] = f.daily["open"]
        f.quotes["high"] = f.quotes["close"]
        f.quotes["low"] = f.quotes["open"]
        f.meta["columns"] = task.FIELDS
        f.meta["received_at"] = "2026-12-16T01:30:00+08:00"
        self.f = f
        self.prior = f.evaluate(windows=[])[0]
        self.requests = {"batch": {"symbol": [f.code]}}

    def evaluate(self):
        f = self.f
        candidate = f.evaluate()[0]
        return build._compare(
            self.prior, candidate, f.daily, f.days, {"batch": (f.quotes, f.meta)}, self.requests
        )

    def test_only_old_evidence_gaps_are_filled(self):
        previous = self.prior.copy()
        frame = self.evaluate()
        self.assertEqual(frame.return_5.iloc[0], 0.123456789)
        self.assertFalse(frame.added_5.iloc[0])
        self.assertEqual(frame.status_10.iloc[0], "unknown_window_status")
        self.assertTrue(pd.isna(frame.return_10.iloc[0]))
        self.assertEqual(frame.status_20.iloc[0], build.ADDED)
        self.assertTrue(frame.prior_return_20.isna().all())
        self.assertTrue(frame.witness_minus_official_20.eq(0).all())
        self.assertTrue((frame.witness_received_at > frame.prior_scheduled_at_20).all())
        self.assertTrue(frame.evaluation_only.all())
        pd.testing.assert_frame_equal(previous, self.prior)

    def test_missing_middle_or_invalid_status_does_not_shift_exit(self):
        self.f.quotes = self.f.quotes.drop(index=10)
        result = self.evaluate()
        self.assertTrue(result.return_20.isna().all())
        self.assertFalse(result.witness_conflict_20.any())
        self.assertFalse(result.full_witness_20.any())
        self.assertEqual(result.exit_date_20.iloc[0], self.f.days[21])

    def test_different_adjustment_isolates_new_and_old_value(self):
        self.f.quotes.loc[2, "open"] *= 2
        result = self.evaluate()
        self.assertEqual(result.status_5.iloc[0], build.CONFLICT)
        self.assertTrue(pd.isna(result.return_5.iloc[0]))
        self.assertEqual(result.prior_return_5.iloc[0], 0.123456789)
        self.assertTrue(result.witness_conflict_20.iloc[1])
        self.assertNotEqual(result.witness_minus_official_20.iloc[1], 0.0)
        self.assertTrue(result.added_20.iloc[3])

    def test_earlier_nonprice_constraints_still_block(self):
        self.f.daily.loc[21, ["trade_status_native", "is_suspended"]] = ["1", True]
        result = self.evaluate()
        self.assertEqual(result.status_20.iloc[0], "planned_exit_suspended")
        self.assertTrue(pd.isna(result.return_20.iloc[0]))
        self.assertTrue(result.added_20.iloc[1])

    def test_no_release_on_incomplete_plan(self):
        saved = {"published_at": "2026-12-15T17:00:00Z"}
        plan = dict(id="fixture", requests=self.requests, missing={}, baseline={})
        with (
            patch.object(build, "cached_windows", return_value={}),
            patch.object(build, "attempts", return_value=[]),
            patch.object(build, "_publish") as publish,
        ):
            status = build._run(None, saved, self.prior, plan, write=True)
            self.assertFalse(status["ready_for_build"])
            self.assertIsNone(status["release"])
            publish.assert_not_called()

    def test_independent_release_keeps_actual_arrival_and_derived_time_and_rejects_tamper(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            settings = SimpleNamespace(warehouse=root, mart=root / "mart")
            result = self.evaluate()
            audit = dict(version="b" * 64, first=build._count(result, 5))
            with patch.object(build, "utc_now", return_value="2026-12-17T00:00:01+00:00"):
                ref = build._publish(settings, result, audit)
            self.assertEqual(ref, build._publish(settings, result, audit))
            saved = PublicationReader(settings).json(ref)
            self.assertEqual(saved["kind"], task.KIND)
            self.assertTrue(pd.Timestamp(saved["derived_at"]) > result.witness_received_at.max())
            self.assertFalse(list(root.rglob("current.json")))
            (root / ref["path"]).write_text(json.dumps(saved | dict(evaluation_only=False)))
            with self.assertRaises(ValueError):
                build._publish(settings, result, audit)
