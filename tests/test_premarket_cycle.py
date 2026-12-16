from contextlib import ExitStack, redirect_stderr
from datetime import datetime
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from quant_core import premarket_review as review
from scripts import premarket


class SingleInspectionTests(TestCase):
    def setUp(self):
        ctx = ExitStack()
        self.addCleanup(ctx.close)
        root = Path(ctx.enter_context(TemporaryDirectory()))
        self.s = SimpleNamespace(warehouse=root, reports=root / "reports")
        self.now = datetime.fromisoformat("2026-12-16T09:01:30+08:00")
        self.today = "2026-12-16"
        self.prior = "2026-12-15"
        self.clock = ctx.enter_context(patch.object(review, "_now", return_value=self.now))
        self.schedule = ctx.enter_context(
            patch.object(review.clock, "sessions", return_value=(self.prior, self.today, {}))
        )
        self.plan: dict = dict(
            day=self.today,
            permitted=True,
            fingerprint="frozen",
            refs=dict(daily={"sha256": "d"}, audit={"sha256": "a"}),
        )
        self.check = dict(
            orders=[],
            executable=False,
            target=self.today,
            on_time=True,
            errors={},
            close_release="d",
            audit_release="a",
            receipt={"sha256": "before"},
        )
        self.events = []
        self.observation: dict = dict(
            status="early_observation_only",
            stop_reason=None,
            attempted=3,
            authentication_transfers=1,
            business_transfers=3,
            http_transfers=4,
            fee_amount=None,
            fees_verified=False,
            checked_at=self.now.isoformat(),
            published_at=self.now.isoformat(),
            before_cutoff=True,
            calls=[dict(state="observed") for _ in range(3)],
        )
        ctx.enter_context(patch.object(review.premarket_state, "plan", return_value=self.plan))
        self.call = ctx.enter_context(patch.object(review.premarket_state, "run", side_effect=self.capture))
        ctx.enter_context(patch.object(review, "run", side_effect=self.notice))

    def capture(self, *args, **kwargs):
        self.events.append("request")
        return self.observation

    def notice(self, settings, *, write=False):
        self.events.append("record" if write else "preview")
        return self.check

    def test_no_requests_on_preview_or_invalid_cli(self):
        self.assertFalse(review.cycle(self.s)["sent"])
        self.assertEqual(self.events, ["preview"])
        self.assertFalse(self.s.reports.exists())
        with redirect_stderr(StringIO()):
            for args in (["cycle", "--w"], ["status", "--write"]):
                with self.assertRaises(SystemExit):
                    premarket.main(args)

    def test_refusal_is_available_before_an_observation(self):
        out = review.cycle(self.s, write=True)
        self.assertEqual(self.events, ["record", "request", "record"])
        self.call.assert_called_once_with(self.s, day=self.today, write=True, expected_fingerprint="frozen")
        self.assertEqual(out["before_capture"], self.check["receipt"])
        self.assertFalse(out["executable"])
        self.assertEqual(out["capture"]["http_transfers"], 4)
        self.assertIsNone(out["capture"]["fee_amount"])

    def test_explicit_boolean_only_and_no_request_on_watch_drift(self):
        for flag in ("false", 1, None):
            with self.assertRaisesRegex(ValueError, "write_flag"):
                review.cycle(self.s, write=flag)
        self.assertFalse(self.s.reports.exists())
        self.plan["refs"]["watch"] = {"sha256": "old"}
        self.check["watch_release"] = "new"
        self.assertEqual(review.cycle(self.s, write=True)["capture_reason"], "anchor_changed")
        self.call.assert_not_called()

    def test_missing_calendar_persists_a_safe_dated_refusal_without_login(self):
        self.schedule.side_effect = ValueError("not-visible")
        first = review.cycle(self.s, write=True)
        self.assertFalse(first["sent"] or first["on_time"] or first["executable"])
        self.assertIsNone(first["target"])
        self.assertEqual(first["requested_day"], self.today)
        self.assertEqual(first["receipt"], review._current(self.s)["receipt"])
        self.assertNotIn("not-visible", str(first))
        self.clock.return_value = datetime.fromisoformat("2026-12-17T08:30:00+08:00")
        last = review.cycle(self.s, write=True)
        self.assertNotEqual(first["version"], last["version"])
        self.assertEqual(last["requested_day"], "2026-12-17")
        self.call.assert_not_called()

    def test_simultaneous_cycle_never_overwrites_active_notice(self):
        with review.exclusive_file_lock(self.s.reports / review.KIND / "cycle.lock"):
            out = review.cycle(self.s, write=True)
        self.assertEqual(out["capture_reason"], "cycle_busy")
        self.assertIsNone(review._current(self.s))
        self.assertTrue((self.s.warehouse / out["receipt"]["path"]).is_file())
        self.call.assert_not_called()

    def test_preflight_crossing_cutoff_cannot_report_earlier_success(self):
        def slow(*args, **kwargs):
            self.clock.return_value = review.clock.cutoff(self.today)
            return self.check

        with patch.object(review, "run", side_effect=slow):
            result = review.cycle(self.s, write=True)
        self.assertFalse(result["on_time"] or result["sent"])
        self.assertEqual(result["capture_reason"], "invalid_preflight_clock")
        self.call.assert_not_called()

    def test_preflight_quota_hold_retains_unsent_evidence(self):
        self.plan.update(permitted=False, reason="premarket_account_hold")
        row = review.cycle(self.s, write=True)
        self.assertFalse(row["sent"])
        self.assertEqual(row["capture_reason"], "premarket_account_hold")
        self.assertIn("cycle_receipt", row)
        self.call.assert_not_called()
        self.plan.update(permitted=True)
        self.call.side_effect = ValueError("premarket_module_hold")
        row = review.cycle(self.s, write=True)
        self.assertFalse(row["sent"])
        self.assertEqual(row["capture_reason"], "premarket_module_hold")

    def test_busy_or_preflight_drift_does_not_claim_an_http_transfer(self):
        for exc in (
            review.LockHeldError("hidden"),
            ValueError("premarket_preflight_changed"),
            ValueError("premarket_day_already_claimed"),
        ):
            self.call.side_effect = exc
            row = review.cycle(self.s, write=True)
            self.assertIs(row["sent"], False)
            self.assertIs(row["capture_attempted"], False)

    def test_auth_failure_and_empty_receipt_have_distinct_outcomes(self):
        self.observation.update(
            status="incomplete_observation",
            attempted=0,
            http_transfers=1,
            business_transfers=0,
            stop_reason="authentication",
        )
        out = review.cycle(self.s, write=True)
        self.assertEqual(out["capture_reason"], "authentication")
        self.assertTrue(out["sent"])
        self.assertEqual(out["capture"]["business_transfers"], 0)
        self.observation.update(attempted=3, http_transfers=4, business_transfers=3, stop_reason=None)
        self.observation["calls"][0]["state"] = "empty"
        out = review.cycle(self.s, write=True)
        self.assertEqual(out["capture_reason"], "empty")
        self.assertFalse(out["executable"])

    def test_duplicate_does_not_send_or_use_another_day(self):
        self.plan.update(permitted=False, reason="day_already_claimed")
        self.assertFalse(review.cycle(self.s, write=True)["capture_attempted"])
        self.schedule.return_value = (self.prior, "2026-12-17", {})
        self.assertEqual(review.cycle(self.s, write=True)["status"], "not_due")
        self.assertEqual(self.events, ["record"])

    def test_late_or_bad_sources_do_not_send(self):
        self.check["audit_release"] = "new"
        self.assertEqual(review.cycle(self.s, write=True)["capture_reason"], "anchor_changed")
        self.check["errors"] = {"support": "ValueError"}
        self.assertFalse(review.cycle(self.s, write=True)["capture_attempted"])
        self.clock.return_value = review.clock.cutoff(self.today)
        with self.assertRaisesRegex(ValueError, "outside_today"):
            review.cycle(self.s, write=True)
        self.call.assert_not_called()

    def test_receipt_is_retained_on_failure_or_late_finish(self):
        self.call.side_effect = OSError("credential-redaction-test")
        result = review.cycle(self.s, write=True)
        self.assertEqual(result["capture_reason"], "OSError")
        self.assertNotIn("credential-redaction", str(result))
        self.assertFalse(result["orders"])
        self.events.clear()
        self.call.side_effect = lambda *a, **kw: setattr(
            self.clock, "return_value", review.clock.cutoff(self.today)
        )
        result = review.cycle(self.s, write=True)
        self.assertTrue(result["refresh_failed"])
        self.assertFalse(result["on_time"])
        self.assertTrue(result["prior_notice_on_time"])
        self.assertTrue(result["stale"])
        self.assertEqual(self.events, ["record"])
        self.assertEqual(result["receipt"], self.check["receipt"])

    def test_slow_final_refresh_does_not_reuse_old_result(self):
        with patch.object(review, "run", side_effect=[self.check, self.check | dict(target="2026-12-17")]):
            out = review.cycle(self.s, write=True)
        self.assertTrue(out["refresh_failed"] and out["stale"])
        self.assertFalse(out["on_time"])
        self.assertEqual(out["target"], self.today)

    def test_never_carries_a_different_session_study(self):
        old = dict(registration={}, summary=dict(through="2026-12-14"))
        with (
            patch.object(review.premarket_state, "status", return_value={"status": "not_attempted"}),
            patch.object(review.premarket_study, "status", return_value=old),
            patch.object(review.PublicationReader, "json", return_value={}),
        ):
            out = review._support(self.s, dict(previous=self.prior, target=self.today))
        self.assertIsNone(out["research_record"])
