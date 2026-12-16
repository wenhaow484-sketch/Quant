from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import pandas as pd

from quant_core import premarket_clock as clock, premarket_review as review
from quant_core.infra.hashing import sha256
from quant_core.infra.publication import write_object


class PremarketTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.s = SimpleNamespace(warehouse=root, reports=root/"reports")
        self.d, self.next = "2026-12-11", "2026-12-14"
        self.now = datetime.fromisoformat(self.next+"T09:14:59+08:00")
        self.inputs = dict(errors={}, implementation=review._implementation(), timing=dict(
            previous=self.d, target=self.next, deadline=clock.cutoff(self.next).isoformat(),
            calendars={}, sources={"daily": {"sha256": "d"}, "audit": {"sha256": "a"}},
            close=dict(strict=False, gates={"daily": True, "minute_bars": False}),
            legacy=dict(clock=[], latest_timely=True, observations=2, timely=1)),
            research=dict(registry=sha256(review.strategy_registry.REGISTRY_PATH), families={}, only_hash=0,
                          long={}, recent={}, threshold=.10))

    def test_strict_deadline_local_foreign_and_future(self):
        self.assertTrue(clock.timely("2026-12-14T01:14:59+00:00", self.next, self.now))
        self.assertFalse(clock.timely("2026-12-14T01:15:00+00:00", self.next, clock.cutoff(self.next)))
        self.assertFalse(clock.timely("2026-12-14T09:14:59.01+08:00", self.next, self.now))
        with self.assertRaises(ValueError):
            clock.timely("2026-12-14T09:14:59", self.next, self.now)

    def test_next_actual_session_skips_weekend_and_closures(self):
        dates = pd.to_datetime(["2026-12-11", "2026-12-15"])
        task = dict(dates=[self.d], calendars={"2026": {"approved": True}})
        with (patch.object(clock.closing_update, "plan", return_value=task),
              patch.object(clock.closing_update, "_calendar", return_value=(dates, {})) as source):
            self.assertEqual(clock.sessions(self.s, self.now)[:2], (self.d, "2026-12-15"))
            self.assertIs(source.call_args.args[-1], False)
            source.return_value = (dates[::-1], {})
            with self.assertRaisesRegex(ValueError, "inconsistent"):
                clock.sessions(self.s, self.now)

    def test_next_year_never_requests_calendar(self):
        task = dict(dates=["2026-12-31"], calendars={"2026": {}})
        with (patch.object(clock.closing_update, "plan", return_value=task),
              patch.object(clock.closing_update, "_calendar", side_effect=[
                  (pd.to_datetime(["2026-12-31"]), {}), (pd.to_datetime(["2027-01-04"]), {})]) as source):
            self.assertEqual(clock.sessions(self.s, self.now)[1], "2027-01-04")
            self.assertTrue(all(c.args[-1] is False for c in source.call_args_list))

    def test_observation_or_technical_transfer_does_not_authorize_orders(self):
        a = review.decision(self.inputs, self.now)
        self.assertIn("close_incomplete", a["reasons"])
        self.assertTrue(a["on_time"])
        self.inputs["timing"]["close"]["strict"] = True
        b = review.decision(self.inputs, clock.cutoff(self.next))
        self.assertNotIn("close_incomplete", b["reasons"])
        self.assertIn("time_expired", b["reasons"])
        for item in (a, b):
            self.assertFalse(item["executable"])
            self.assertIn("no_accepted_strategy", item["reasons"])
            self.assertIn("fees_unverified", item["reasons"])
            self.assertIn("account_unverified", item["reasons"])
            self.assertIsNone(item["plan"]["exits"])
            self.assertEqual(item["orders"], [])

    def test_missing_or_corrupt_evidence_preview_is_read_only(self):
        with self.assertRaisesRegex(ValueError,"write_flag"):
            review.run(self.s,write="false")
        with (patch.object(clock, "review", side_effect=ValueError("secret")),
              patch.object(review, "research", side_effect=KeyError("secret"))):
            row = review.run(self.s)
        self.assertFalse(row["on_time"])
        self.assertNotIn("secret", str(row))
        self.assertIn("source_error", row["reasons"])
        self.assertIsNone(review.status(self.s))
        self.assertFalse(self.s.reports.exists())

    def test_crossing_during_pointer_publish_supersedes_initial_notice(self):
        publish = review.update_pointer
        with (
            patch.object(review, "_now", return_value=self.now) as now,
            patch.object(review, "_inspect", return_value=self.inputs),
            patch.object(clock, "report_refs", return_value=self.inputs["timing"]["sources"]),
        ):

            def cross(path, value):
                publish(path, value)
                now.return_value = clock.cutoff(self.next)

            with patch.object(review, "update_pointer", side_effect=cross):
                out = review.run(self.s, write=True)
        self.assertFalse(out["on_time"] or out["executable"])
        self.assertIn("time_expired", out["reasons"])
        self.assertFalse(review._current(self.s)["on_time"])

    def test_idempotent_status_stale_warning_and_previous_pin(self):
        refs = self.inputs["timing"]["sources"]
        with (patch.object(review, "_now", return_value=self.now) as now,
              patch.object(review, "_inspect", return_value=self.inputs),
              patch.object(clock, "report_refs", return_value=refs) as source,
              patch.object(clock, "sessions", return_value=(self.d, self.next, {}))):
            first = review.run(self.s, write=True)
            self.assertEqual(first, review.run(self.s, write=True))
            self.assertFalse(review.status(self.s)["stale"])
            with patch.object(review, "_implementation", return_value={"changed": "marker"}):
                self.assertTrue(review.status(self.s)["stale"])
            source.return_value = {"new": "version"}
            self.assertTrue(review.status(self.s)["stale"])
            with self.assertRaisesRegex(ValueError, "sources_changed"):
                review.run(self.s, write=True)
            source.return_value = refs
            now.return_value = clock.cutoff(self.next)
            self.assertIn(review.REASONS["time_expired"], review.status(self.s)["warnings"])
            second = review.run(self.s, write=True)
            self.assertFalse(second["on_time"])
            self.assertEqual(review._current(self.s)["previous"], first["receipt"])
            self.assertNotEqual(first["receipt"], second["receipt"])

    def test_status_rejects_digest_valid_edited_decisions(self):
        home = self.s.reports/review.KIND
        doc = review.decision(self.inputs, self.now) | dict(executable=True)
        ref = write_object(self.s, home/"runs", doc)
        (home/"current.json").write_text(json.dumps(ref), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "invalid_premarket_notice"):
            review.status(self.s)

    def test_no_minimum_or_zero_imputed_and_both_drawdown_signs(self):
        self.assertIsNone(review._risk([])["minimum"])
        self.assertEqual(review._risk([-.1, .11, -.25]), dict(n=3, minimum=.1, exceeds=2))
        for invalid in (float("nan"), False, None, float("inf")):
            with self.assertRaises(ValueError):
                review._risk([invalid])

    def test_marker_crossing_deadline_cannot_be_advertised_as_timely(self):
        with (patch.object(review, "_now", side_effect=[self.now, clock.cutoff(self.next)]),
              patch.object(review, "_inspect", return_value=self.inputs),
              patch.object(clock, "report_refs", return_value=self.inputs["timing"]["sources"])):
            with self.assertRaisesRegex(ValueError, "deadline_crossed"):
                review.run(self.s, write=True)
        self.assertIsNone(review._current(self.s))
