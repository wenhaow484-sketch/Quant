"""冻结历史任务、增量传输、严格验收彼此独立。"""

from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import pandas as pd

from quant_core import after_close_priority as gate, minute_job as job, minute_supervisor as control
from quant_core.infra.artifacts import json_new
from quant_core.locking import exclusive_file_lock
from quant_core.provider import ProviderError
from quant_core.request_control import BILLING_TIMEZONE


PREV = "2026-12-15"
TODAY = "2026-12-16"
BASE = datetime(2026, 12, 16, 1, tzinfo=BILLING_TIMEZONE)


class AdmissionTests(TestCase):
    def test_real_calendar_including_holidays_and_quiet_windows(self):
        task = dict(dates=[PREV, TODAY], new=[TODAY])
        with (patch.object(gate.closing_update, "plan", return_value=task),
              patch.object(gate, "comparison_request_failed", return_value=False),
              patch.object(gate.minute_catalog, "partitions", return_value=[{"day": PREV}]),
              patch.object(gate, "audit_stock_day", return_value={"status": "complete", "expected": 12}),
              patch.object(gate, "_received_minutes", return_value=(4, "version")) as read):
            first = gate.minute_transfer_admission(None, BASE)
            self.assertEqual((first["day"], first["ready"], first["isolated"]), (PREV, True, 4))
            self.assertEqual(first["until"], BASE.replace(hour=20, minute=20).isoformat())
            self.assertFalse(gate.history_admission(None, BASE)["ready"])
            for hour, minute in [(20, 20), (20, 30), (22, 29), (22, 39)]:
                self.assertFalse(gate.minute_transfer_admission(None, BASE.replace(hour=hour, minute=minute))["ready"])
            missed = gate.minute_transfer_admission(None, BASE.replace(hour=20, minute=40))
            self.assertEqual(missed["missed_minute"], [TODAY])
            self.assertEqual(missed["missed_daily"], [TODAY])
            self.assertFalse(missed["ready"])
            read.assert_called_once()
            task.update(dates=[PREV], new=[])
            holiday = gate.minute_transfer_admission(None, BASE.replace(hour=20, minute=30))
            self.assertTrue(holiday["ready"])
            self.assertEqual(holiday["until"], (BASE + timedelta(days=1)).replace(hour=0).isoformat())
            task.update(dates=[TODAY])
            self.assertIsNone(gate.latest_due_day(None, BASE))
            self.assertFalse(gate.minute_transfer_admission(None, BASE)["ready"])
        with patch.object(gate.closing_update, "plan", side_effect=ValueError):
            self.assertFalse(gate.minute_transfer_admission(None, BASE)["ready"])

    def test_incomplete_daily_or_unreadable_or_missing_prior_session_blocks(self):
        task = dict(dates=["2026-12-14", PREV, TODAY], new=[TODAY])
        with (patch.object(gate.closing_update, "plan", return_value=task),
              patch.object(gate, "_increment_pending", return_value=False),
              patch.object(gate, "comparison_request_failed", return_value=False),
              patch.object(gate.minute_catalog, "partitions", return_value=[{"day": PREV}]) as parts,
              patch.object(gate, "audit_stock_day", return_value={"status": "partial", "expected": 10}) as daily,
              patch.object(gate, "_received_minutes", side_effect=ValueError("private")) as read):
            self.assertEqual(gate.minute_transfer_admission(None, BASE)["missed_minute"], ["2026-12-14"])
            parts.return_value.append({"day": "2026-12-14"})
            self.assertEqual(gate.minute_transfer_admission(None, BASE)["pending"], ["日线行情"])
            read.assert_not_called()
            daily.return_value["status"] = "complete"
            result = gate.minute_transfer_admission(None, BASE)
            self.assertFalse(result["ready"])
            self.assertNotIn("private", str(result))

    def test_only_price_isolation_with_full_evidence_can_pass(self):
        ref = {"day": PREV, "version": "v", "ref": "manifest"}
        base = dict(stock_code="a", security_id=1, is_suspended=False)
        roster = pd.DataFrame([base])
        fields = dict(n=240, n_times=240, batch_ok=True, session_ok=True, value_ok=True, direct_ok=True,
                      request_failed=False, invalid_schema=False, identity_warning=False,
                      shares_verified=True, cny_verified=True, status="daily_price_difference")
        actual = pd.DataFrame([dict(**base, **fields, adjustment=a) for a in gate.METHODS])
        reasons = dict(daily_price_difference=1, unresolved_stock_rows=1)
        result = dict(complete=False, issues=[], adjustments={
            a: dict(accepted=0, suspended=0, issues=reasons.copy()) for a in gate.METHODS})
        raw = dict(params=dict(symbol=["a"]), data="p", wire="w")
        manifest = dict(inputs=dict(source="s", raw={a: ["raw"] for a in gate.METHODS}, failed={}),
                        files={"coverage": "coverage"}, statistics={a: dict(unmatched_rows=0) for a in gate.METHODS})
        with (patch.object(gate.minute_catalog, "partitions", return_value=[ref]),
              patch.object(gate, "build_plan", return_value=dict(days={PREV: "s"})),
              patch.object(gate, "day_reference", return_value=roster),
              patch.object(gate, "PublicationReader") as reader,
              patch.object(gate, "compatible_quality", return_value=True),
              patch.object(gate, "inspect_publication", return_value=result),
              patch.object(gate.data_api, "read_pinned_parquet", return_value=actual),
              patch.object(gate, "verify_files") as verify):
            reader.return_value.json.side_effect = lambda ref: manifest if ref == "manifest" else raw
            self.assertEqual(gate._received_minutes(None, PREV, 1), (2, "v"))
            self.assertFalse(result["complete"])
            verify.assert_called_once()
            for field in ("n", "n_times", "batch_ok", "session_ok", "direct_ok", "value_ok",
                          "cny_verified", "shares_verified", "security_id", "is_suspended"):
                with self.subTest(field=field):
                    before = actual.at[0, field]
                    actual.at[0, field] = 0 if field in {"n", "n_times", "security_id"} else not before
                    with self.assertRaises(ValueError):
                        gate._received_minutes(None, PREV, 1)
                    actual.at[0, field] = before
            raw["params"]["symbol"] = ["b"]
            with self.assertRaisesRegex(ValueError, "request_membership"):
                gate._received_minutes(None, PREV, 1)
            raw["params"]["symbol"] = ["a"]
            result["adjustments"]["post"]["issues"]["request_failed"] = 1
            with self.assertRaisesRegex(ValueError, "incomplete"):
                gate._received_minutes(None, PREV, 1)


class SupervisorTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        config = root / "config"
        config.touch()
        self.s = SimpleNamespace(reports=root, state=root, config_path=config, warehouse=root)
        self.folder = job.job_folder(self.s, job.START, job.END, 512)
        self.folder.mkdir(parents=True)
        self.open = dict(day=PREV, ready=True, pending=[], until=(datetime.now(BILLING_TIMEZONE)
                         + timedelta(hours=1)).isoformat(), isolated=4)

    def test_quota_restart_restores_backoff_and_only_success_clears(self):
        until = time_future()
        worker = job.Backfill(self.s, self.folder, True, admission_until=until)
        worker.day = PREV
        with patch.object(worker.control, "next_retry_at", return_value=worker.control.clock()):
            with self.assertRaises(job.HistoryQuotaWait):
                worker.pause("rate_limit", "stock_minute")
        self.assertEqual(control._saved(self.folder)["rate_waits"], 1)
        job.state(self.folder, "waiting_for_close", day=TODAY)
        with (patch.object(job, "_run_pass") as run, patch.object(job, "wait_until") as sleep):
            self.assertEqual(job.run(self.s)["phase"], "waiting_quota")
            run.assert_not_called()
            sleep.assert_not_called()
        resumed = job.Backfill(self.s, self.folder, True, admission_until=until)
        with patch.object(resumed.control, "next_retry_at", return_value=resumed.control.clock()):
            with self.assertRaises(job.HistoryQuotaWait) as exc:
                resumed.pause("rate_limit", "stock_minute")
            self.assertGreater(exc.exception.until - resumed.control.clock(), 115)
        self.assertEqual(control._saved(self.folder)["rate_waits"], 2)
        resumed.provider = object()
        with (patch.object(job, "cached_raw", return_value=None), patch.object(job, "save_response", return_value={})):
            resumed.request("get_stock_min", {"symbol": ["a"]})
        self.assertEqual(json.loads(resumed.quota_path.read_bytes())["phase"], "cleared")
        self.assertEqual(job.Backfill(self.s, self.folder, True, admission_until=until).rate_waits, 0)

    def test_no_progress_guard_counts_billing_days_across_workers(self):
        for i, days in enumerate((0, 0, 1, 2, 3)):
            worker = job.Backfill(self.s, self.folder, True, admission_until=time_future())
            worker.control.clock = lambda: (BASE + timedelta(days=days)).timestamp()
            if i == 4:
                with self.assertRaisesRegex(ProviderError, "repeated_quota_resets_without_progress"):
                    worker.pause("client_daily_limit", "stock_minute")
            else:
                with self.assertRaises(job.HistoryQuotaWait):
                    worker.pause("client_daily_limit", "stock_minute")
                self.assertEqual(worker.resets_without_success, days + 1)

    def test_previous_increment_transport_gaps_cannot_age_out(self):
        old = "2026-12-14"
        common = dict(expected=2, coverage={"accepted": 2}, securities=2, rows=480,
                      shares_verified=2, cny_verified=2, unmatched_rows=0)
        prior = dict(day=old, ref={"sha256":"current"}, statistics={a:common.copy() for a in job.METHODS})
        task = dict(dates=[old, PREV, TODAY], new=[TODAY])
        with (patch.object(gate.closing_update, "plan", return_value=task),
              patch.object(gate.minute_catalog, "partitions", return_value=[prior, {"day":PREV}]),
              patch.object(gate, "audit_stock_day", return_value={"status":"complete", "expected":2}),
              patch.object(gate, "_received_minutes", return_value=(0, "version"))):
            self.assertTrue(gate.minute_transfer_admission(self.s, BASE)["ready"])
            prior["statistics"]["post"]["coverage"] = {"accepted":1, "request_failed":1}
            self.assertEqual(gate.minute_transfer_admission(self.s, BASE)["incomplete_minutes"], [old])
            prior["statistics"]["post"] = common.copy()
            pointer = job.job_folder(self.s, old, old, 512) / "days" / (old + ".json")
            json_new(pointer, {"publication":prior["ref"], "daily_comparison_failed":["a"]})
            self.assertEqual(gate.minute_transfer_admission(self.s, BASE)["incomplete_minutes"], [old])
            prior["ref"] = {"sha256":"new"}
            self.assertFalse(gate.comparison_request_failed(self.s, prior))

    def test_wait_survives_contended_optional_progress_read(self):
        json_new(self.folder / "plan.json", {})
        with (patch.object(control, "minute_transfer_admission", return_value=self.open | {"ready":False}),
              patch.object(job, "_read_plan", return_value=({}, {"days": {}})),
              patch.object(job, "partitions", side_effect=control.duckdb.IOException("busy"))):
            result = job.run(self.s)
        self.assertEqual(result["phase"], "waiting_for_close")
        self.assertIsNone(result["next_day"])

    def test_wait_date_outside_plan_and_first_run_are_safe(self):
        job.state(self.folder, "waiting_for_close", day=TODAY)
        before = (self.folder / "run.json").read_bytes()
        with (patch.object(job, "describe", return_value=dict(sessions=1)),
              patch.object(job, "partitions", return_value=[]),
              patch.object(job, "day_reference", return_value="roster"),
              patch.object(job, "batches", return_value=[])):
            self.assertNotIn("raw_in_progress", job.status(self.s))
            json_new(self.folder / "plan.json", {})
            plan = dict(days={"2024-03-15": "key"}, sources={"key": "source"})
            with patch.object(job, "_read_plan", return_value=({}, plan)):
                report = job.status(self.s)
            self.assertEqual(report["raw_in_progress"]["day"], "2024-03-15")
            self.assertEqual(report["worker"]["day"], TODAY)
            self.assertEqual(report["next_unindexed_day"], "2024-03-15")
            self.assertEqual(before, (self.folder / "run.json").read_bytes())

    def test_close_owns_priority_and_wait_has_no_writer_lock(self):
        with (patch.object(control, "minute_transfer_admission", return_value=self.open.copy()),
              patch.object(job, "_run_pass") as run,
              exclusive_file_lock(self.s.state / "after_close.lock")):
            self.assertEqual(job.run(self.s)["phase"], "waiting_for_close")
            run.assert_not_called()
            saved = json.loads((self.folder / "transfer_admission.json").read_bytes())
            self.assertFalse(saved["ready"])
            with exclusive_file_lock(self.s.state / (job.KIND + ".lock")):
                self.assertFalse(control._saved(self.folder)["ready"])
            worker = job.Backfill(self.s, self.folder, True, admission_until=time_future())
            with self.assertRaisesRegex(ProviderError, "closing_job_active"):
                worker.check_priority()
            worker.admission_until = 0
            with self.assertRaisesRegex(ProviderError, "history_billing_day_ended"):
                worker.check_priority()

    def test_sticky_authentication_and_bounded_network_pause(self):
        with (patch.object(control, "minute_transfer_admission", return_value=self.open),
              patch.object(job, "_run_pass") as run, patch.object(job, "wait_until") as sleep):
            job.state(self.folder, "interrupted", day=PREV, category="authentication",
                      config_mtime_ns=self.s.config_path.stat().st_mtime_ns)
            self.assertEqual(job.run(self.s, wait=True)["phase"], "needs_review")
            run.assert_not_called()
            job.state(self.folder, "interrupted", day=PREV, category="repeated_service_failure")
            run.side_effect = [ProviderError("repeated_service_failure"), {"phase": "finished"}]
            self.assertEqual(job.run(self.s, wait=True)["phase"], "finished")
            self.assertEqual(run.call_count, 2)
            sleep.assert_called_once()
            self.assertEqual(control._saved(self.folder)["phase"], "waiting_for_service")
            self.assertEqual(job.run(self.s)["phase"], "waiting_for_service")
            self.assertEqual(run.call_count, 2)
            job.state(self.folder, "interrupted", day=PREV, category="network_or_timeout")
            run.side_effect = ProviderError("network_or_timeout")
            with self.assertRaises(ProviderError):
                job.run(self.s, wait=True)
            self.assertEqual(run.call_count, 6)
            self.assertEqual(sleep.call_count, 4)

    def test_pilot_does_not_restart_max_days_and_quota_yields(self):
        with (patch.object(control, "minute_transfer_admission", return_value=self.open),
              patch.object(job, "_run_pass", side_effect=ProviderError("network_or_timeout")) as run,
              patch.object(job, "wait_until") as sleep):
            with self.assertRaises(ProviderError):
                job.run(self.s, wait=True, max_days=1)
            run.assert_called_once()
            sleep.assert_not_called()
            worker = job.Backfill(self.s, self.folder, True, admission_until=time_future())
            with self.assertRaises(job.HistoryQuotaWait):
                worker.pause("client_daily_limit", "stock_minute")
            sleep.assert_not_called()
            self.assertEqual(control._saved(self.folder)["phase"], "waiting_quota")


def time_future():
    return datetime.now(BILLING_TIMEZONE).timestamp() + 3600
