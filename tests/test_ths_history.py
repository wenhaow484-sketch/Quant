import contextlib
from datetime import datetime, timedelta
import io
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from quant_core import ths_history as history, ths_history_budget as budget
from quant_core import ths_index_job as job, ths_index_store as store
from quant_core.config import load_settings
from quant_core.infra.locking import LockHeldError, exclusive_file_lock
from quant_core.infra.publication import PublicationReader
from scripts import ths_history as cli


DAY = "2024-01-04"
EARLY = "2019-12-31"
NOW = datetime.fromisoformat("2024-01-05T01:30:00+08:00")
CODE = "885001.TI"


class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        with patch.dict(os.environ, {"QUANT_DATA_ROOT": tmp.name}):
            self.settings = load_settings()
        self.provider = Mock()
        self.provider.quota.return_value = {k: dict(limit=1_000_000, remaining=1_000_000)
                                            for k in ("basic", "market")}
        self.gate = dict(ready=True, day=DAY, daily=dict(expected=5000), pending=[])

    def simulate(self, *patches):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        return [stack.enter_context(p) for p in patches]

    def setup_data(self):
        row = dict(trade_date=DAY, index_code=CODE, name="sample", group="concept", block_code="001042_309059",
                   priority=1, start_date="2013-01-04", end_date=None, scope="test")
        receipt = store.save_raw(self.settings, "directory", {}, {}, DAY)
        store.save_partition(self.settings, "directory", DAY, receipt, [row], store.DIRECTORY_COLUMNS)
        self.simulate(patch.object(history, "admission", return_value=self.gate),
                      patch.object(job, "latest_closed_day", return_value=DAY),
                      patch.object(job, "trading_days", side_effect=lambda _, start, end:
                                   [d for d in (EARLY, DAY) if start <= d <= end]))

    def run_scope(self, name="members", **options):
        with exclusive_file_lock(self.settings.state / "after_close.lock"):
            return history.run_locked(self.settings, self.provider, DAY, only=name, **options)

    def test_cli_requires_exact_write_and_bound_options(self):
        with patch.object(history, "run") as run, contextlib.redirect_stderr(io.StringIO()):
            for args in (["run"], ["run", "--wri"], ["status", "--write"], ["plan", "--write"],
                         ["run", "--write", "--max-calls", "0"], ["run", "--write", "--max-seconds", "601"]):
                with self.assertRaises(SystemExit):
                    cli.main(args)
            run.assert_not_called()
        with patch.object(cli, "load_settings", return_value=self.settings), \
                patch.object(history, "ThsIndexProvider") as provider, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main([]), 0)
            self.assertEqual(cli.main(["plan"]), 0)
            provider.assert_not_called()
            self.assertFalse(self.settings.warehouse.exists())

    def test_latest_closed_and_increment_only_no_minute_dependency(self):
        complete = dict(status="complete", expected=4, finance=dict(status="complete", checked=4))
        with patch.object(job, "latest_closed_day", return_value=DAY), \
                patch.object(history.closing_update, "plan", return_value=dict(dates=[DAY])), \
                patch.object(history, "audit_stock_day", return_value=complete) as read, \
                patch.object(history.after_close_audit, "index_check", return_value=dict(ok=True, codes=2)) as idx:
            self.assertTrue(history.admission(self.settings, NOW)["ready"])
            self.assertEqual([c.args[1] for c in read.call_args_list], ["daily", "opening_auction"])
            idx.return_value = dict(ok=False, codes=2)
            self.assertEqual(history.admission(self.settings, NOW)["pending"], ["ths"])
            read.return_value = dict(status="partial", expected=4)
            self.assertEqual(history.admission(self.settings, NOW)["pending"],
                             ["finance", "daily", "opening_auction", "ths"])
            earlier = NOW.replace(day=4, hour=19)
            self.assertEqual(history.admission(self.settings, earlier)["pending"], ["before_evening_close"])
        with patch.object(job, "latest_closed_day", side_effect=ValueError):
            self.assertEqual(history.admission(self.settings, NOW)["pending"], ["calendar"])

    def test_overlap_and_stale_day_fail_before_credential_or_data_request(self):
        with patch.object(history, "datetime") as clock, exclusive_file_lock(self.settings.state / "after_close.lock"):
            clock.now.return_value = NOW
            with self.assertRaises(LockHeldError):
                history.run(self.settings)
        with exclusive_file_lock(self.settings.state / "ths_indices_after_close.lock"), self.assertRaises(LockHeldError):
            self.run_scope()
        with patch.object(history, "admission", return_value=self.gate):
            result = history.run_locked(self.settings, self.provider, EARLY)
            self.assertEqual(result["reason"], "stale_day")
        with patch.object(history, "admission", return_value=self.gate | dict(ready=False)):
            self.assertEqual(self.run_scope()["reason"], "daily_pending")
        self.provider.quota.assert_not_called()
        self.assertFalse(self.settings.reports.exists())

    def test_two_lists_resume_independently_and_expose_before_after_evidence(self):
        self.setup_data()
        data = {"errorcode": 0, "dataVol": 3, "tables": [{"table": {
            "p03473_f001": [DAY], "p03473_f002": ["600000.SH"], "p03473_f003": ["one"]}}]}
        self.provider.client.request.side_effect = [data, history.ServiceError("provider", -4001)]
        first = self.run_scope(max_calls=1)
        self.assertEqual(first["status"], "checkpoint")
        stage = first["stages"]["member_history"]
        self.assertEqual((stage["published"], stage["next_kind"]), (1, "block"))
        self.assertEqual(stage["added_partitions"], {"index_members": 1})
        self.assertEqual(first["budget"]["charged_or_reserved"]["basic"], 3)
        diff = PublicationReader(self.settings).json(stage["changes"])
        change, = diff["changes"]
        self.assertIsNone(change["before"])
        original = change["after"]
        self.assertEqual(store._decoded(self.settings, original["receipt_id"])["response"], data)
        second = self.run_scope()
        self.assertEqual(second["stages"]["member_history"]["status"], "source_gaps")
        self.assertEqual(second["budget"]["charged_or_reserved"]["basic"], 48_000)
        self.assertEqual(second["budget"]["unknown_billing_calls"], 1)
        third = self.run_scope()
        self.assertEqual(third["budget"]["calls"], 0)
        self.assertEqual(history.latest(self.settings), third)
        self.assertEqual(store._refs(self.settings, "index_members"), [original])
        self.assertEqual(self.provider.client.request.call_count, 2)
        self.assertEqual(store.validate(self.settings)["integrity"], "verified")

    def test_protect_live_reserve_and_both_run_caps(self):
        self.setup_data()
        for options in (dict(max_cells=35_999), dict(max_basic_cells=35_999)):
            out = self.run_scope(**options)
            self.assertEqual(out["status"], "checkpoint")
            self.assertEqual(out["budget"]["calls"], 0)
        self.provider.quota.assert_not_called()
        self.provider.quota.return_value["basic"]["remaining"] = 300_000
        out = self.run_scope()
        self.assertEqual(out["status"], "quota_reserve")
        window = out["budget"]["last_preflight"]["basic"]
        self.assertEqual(window["reserve"], 200_000 + out["reserves"]["basic"] + 10_000)
        self.provider.client.request.assert_not_called()

    def test_rate_limit_no_blind_retry_and_unknown_charge_kept(self):
        self.setup_data()
        self.provider.client.request.side_effect = history.ServiceError("rate_limit", 429)
        report = self.run_scope()
        self.assertEqual(report["status"], "provider_paused")
        self.provider.client.request.assert_called_once()
        self.assertEqual(report["budget"]["charged_or_reserved"]["basic"], 36_000)
        ledger = json.loads((self.settings.state / store.KIND / "ifind_budget.json").read_bytes())
        self.assertEqual(ledger["basic"], 964_000)

    def test_market_basic_shared_cap_and_day_change_while_checking_quota(self):
        now = datetime.now(job.CHINA)
        bounded = budget.HistoryProvider(self.provider, budget.Limits(max_cells=12), now, DAY)
        job.budgeted_request(self.settings, bounded, "basic", 10, lambda: {"dataVol": 5})
        job.budgeted_request(self.settings, bounded, "market", 7, lambda: {"dataVol": 7})
        with self.assertRaisesRegex(budget.Paused, "max_cells"):
            job.budgeted_request(self.settings, bounded, "basic", 1, self.fail)
        self.assertEqual(bounded.summary()["charged_or_reserved"], dict(basic=5, market=7))
        for shifted, reason in [(NOW + timedelta(days=1), "day_changed"), (NOW.replace(hour=15), "new_close_due")]:
            with patch.object(budget, "datetime") as clock, self.assertRaisesRegex(budget.Paused, reason):
                clock.now.side_effect = [NOW, shifted]
                bounded = budget.HistoryProvider(self.provider, budget.Limits(), NOW, DAY)
                job.budgeted_request(self.settings, bounded, "market", 1, self.fail)
            self.assertEqual(bounded.calls, 0)

    def test_unknown_overrun_and_timeout_stop_before_another_charge(self):
        now = datetime.now(job.CHINA)
        bounded = budget.HistoryProvider(self.provider, budget.Limits(max_market_cells=7), now, DAY)
        with self.assertRaisesRegex(budget.Paused, "max_market_cells"):
            job.budgeted_request(self.settings, bounded, "market", 8, self.fail)
        with patch.object(budget, "monotonic", return_value=bounded.deadline), \
                self.assertRaisesRegex(budget.Paused, "deadline"):
            job.budgeted_request(self.settings, bounded, "market", 7, self.fail)
        self.provider.quota.assert_not_called()
        job.budgeted_request(self.settings, bounded, "market", 7, lambda: {"dataVol": 8})
        with self.assertRaisesRegex(budget.Paused, "upper_bound_exceeded"):
            job.budgeted_request(self.settings, bounded, "basic", 1, self.fail)
        self.assertEqual(bounded.summary()["charged_or_reserved"]["market"], 8)

    def test_last_success_is_auditable_if_cap_stops_mid_batch(self):
        self.setup_data()
        self.provider.client.request.return_value = {"errorcode": 0, "dataVol": 3, "tables": [{"table": {
            "p03473_f001": [DAY], "p03473_f002": ["600000.SH"], "p03473_f003": ["one"]}}]}
        out = self.run_scope(max_basic_cells=48_000)
        self.assertEqual(out["reason"], "max_basic_cells")
        stage = out["stages"]["member_history"]
        self.assertEqual(stage["reserved_or_billed"]["basic"], 3)
        self.assertEqual(stage["added_partitions"], {"index_members": 1})
        self.assertEqual(stage["business_calls"], 1)
        self.provider.client.request.assert_called_once()

    def test_early_price_gate_no_old_request_and_no_unverified_amount_retry(self):
        self.setup_data()
        raw = store.save_raw(self.settings, "quotes", {}, {}, DAY)
        row = dict(trade_date=DAY, index_code=CODE, **dict.fromkeys(store.QUOTE_FIELDS, 12.0),
                   all_fields=False)
        row.update(amount=None, open=None)
        store.save_partition(self.settings, "quotes", DAY, raw, [row], store.QUOTE_COLUMNS)
        self.run_scope("early_quotes")
        self.run_scope("early_amounts")
        self.run_scope("quotes")
        self.provider.quota.assert_not_called()
        self.provider.client.request.return_value = dict(errorcode=0, dataVol=1, tables=[])
        first = self.run_scope("amounts")
        self.assertEqual(first["stages"]["amount_history"]["verified"], 0)
        self.run_scope("amounts")
        self.provider.client.request.assert_called_once()
        self.assertEqual(store._quote_query(self.settings, DAY, DAY, "select amount from quotes"), [{"amount": None}])
        progress = history._progress(self.settings, job.MODERN_START, DAY)
        self.assertEqual(progress["amounts"], dict(missing=1, known_gaps=1, unrequested=0))

    def test_eligible_early_quotes_only_fetch_missing_days_once(self):
        self.setup_data()
        raw = store.save_raw(self.settings, "quotes", {}, {}, DAY)
        row = dict(trade_date=DAY, index_code=CODE, **dict.fromkeys(store.QUOTE_FIELDS, 12.0), all_fields=True)
        store.save_partition(self.settings, "quotes", DAY, raw, [row], store.QUOTE_COLUMNS)
        self.provider.quotes.return_value = dict(errorcode=0, dataVol=7, tables=[dict(
            thscode=CODE, time=[EARLY], table={k: [12.0] for k in (*store.QUOTE_FIELDS[:-1], "amt")})])
        first = self.run_scope("early_quotes")
        self.assertEqual(first["stages"]["early_index_history"]["added_partitions"],
                         {"quotes": 1, "quote_checks": 1})
        self.assertEqual(self.run_scope("early_quotes")["budget"]["calls"], 0)
        self.provider.quotes.assert_called_once_with([CODE], EARLY, EARLY)
        self.assertEqual(store.quote_pairs(self.settings, EARLY, DAY), {(CODE, EARLY), (CODE, DAY)})

    def test_primary_slots_and_manual_retry_do_not_race(self):
        with patch.object(history, "datetime") as clock, patch.object(history, "run_locked") as start, \
                patch.object(history, "exclusive_file_lock") as lock:
            for hour in (20, 22):
                for minute in (10, 19, 20, 29, 30, 31, 40):
                    clock.now.return_value = NOW.replace(hour=hour, minute=minute)
                    self.assertEqual(history.run(self.settings)["reason"], "scheduled_update_due")
                self.assertFalse(budget.update_due(NOW.replace(hour=hour, minute=9), 600))
                self.assertFalse(budget.update_due(NOW.replace(hour=hour, minute=41), 600))
            lock.assert_not_called()
            clock.now.side_effect = [NOW.replace(hour=22, minute=9, second=59), NOW.replace(hour=22, minute=10)]
            self.assertEqual(history.run(self.settings)["reason"], "scheduled_update_due")
            lock.assert_called_once()
            start.assert_not_called()

    def test_rollover_after_each_lock_and_during_admission(self):
        tomorrow = NOW + timedelta(days=1)
        with patch.object(history, "datetime") as clock, patch.object(history, "admission") as gate:
            clock.now.side_effect = [NOW, tomorrow]
            self.assertEqual(history.run(self.settings)["reason"], "day_changed")
            clock.now.side_effect = [tomorrow]
            self.assertEqual(history.run_locked(self.settings, self.provider, DAY,
                                               origin_date=NOW.date())["reason"], "day_changed")
            clock.now.side_effect = [NOW, NOW, NOW.replace(hour=20, minute=15)]
            self.assertEqual(history.run(self.settings)["reason"], "scheduled_update_due")
            gate.assert_not_called()
        self.setup_data()
        with patch.object(history, "datetime") as clock, patch.object(budget, "datetime") as wall:
            clock.now.return_value = NOW.replace(hour=20, minute=31)
            wall.now.return_value = tomorrow
            # The scheduled owner may enter its own time slot, but cannot pay
            # for a request after midnight while awaiting its local checks.
            out = history.run_locked(self.settings, self.provider, DAY, origin_date=NOW.date(), only="members")
            self.assertEqual((out["status"], out["reason"]), ("checkpoint", "day_changed"))
            self.provider.quota.assert_not_called()

    def test_sleep_during_ledger_write_releases_only_unsent_reservation(self):
        start = NOW.replace(hour=22, minute=8)
        for shifted, reason in [(start + timedelta(minutes=11), "deadline"),
                                (start + timedelta(minutes=23), "scheduled_update_due"),
                                (start + timedelta(days=1), "day_changed")]:
            bounded = budget.HistoryProvider(self.provider, budget.Limits(), start, DAY, independent=True)
            with patch.object(budget, "datetime") as clock, self.assertRaisesRegex(budget.Paused, reason):
                clock.now.side_effect = [start, start, shifted]
                job.budgeted_request(self.settings, bounded, "market", 7, self.fail)
            self.assertEqual((bounded.calls, bounded.charged["market"], bounded.unknown), (0, 0, 0))
            ledger = json.loads((self.settings.state / store.KIND / "ifind_budget.json").read_bytes())
            self.assertEqual(ledger["market"], 1_000_000)

    def test_member_batch_uses_one_catalogue_scan_and_keeps_call_ceiling(self):
        bounded = budget.HistoryProvider(self.provider, budget.Limits(), NOW, DAY)
        with patch.object(history.members, "run_members", return_value=dict(status="batch_limit", calls=128)) as run:
            result = history._collect(self.settings, bounded, DAY, "members", job.MODERN_START, DAY, 10_000)
            self.assertEqual(result["calls"], 128)
            run.assert_called_once_with(self.settings, bounded, job.MODERN_START, DAY,
                                        kind="both", max_calls=128, queued_reserve=10_000)

    def test_amount_budget_is_separate_from_the_scheduled_mixed_pass(self):
        limits = budget.Limits(max_basic_cells=17_000, max_cells=18_000, max_calls=25)
        worker = budget.HistoryProvider(self.provider, limits, NOW, DAY)
        worker.charged.update(basic=200, market=4_000)
        worker.calls = 3
        with patch.object(history.members, "_catalog", return_value=[CODE]), patch.object(history.amounts, "run") as run:
            for dedicated, room in [(False, 2_000), (True, 13_800)]:
                history._collect(self.settings, worker, DAY, "amounts", job.MODERN_START, DAY, 10_444,
                                 dedicated=dedicated)
                self.assertEqual(run.call_args.kwargs["max_cells"], room)
                self.assertEqual(run.call_args.kwargs["max_calls"], 22)
                self.assertEqual(run.call_args.kwargs["queued_reserve"], 10_444)

    def test_breadth_dedicated_and_mixed_share_the_original_cap(self):
        limits = budget.Limits(max_calls=90)
        worker = budget.HistoryProvider(self.provider, limits, NOW, DAY)
        worker.calls = 7
        progress = dict(breadth=dict(unrequested=10000, known_gaps=0))
        with patch.object(history.members, "interval_status", return_value=progress), \
                patch.object(history.members, "run_breadth") as run:
            for dedicated, expected in [(True, 83), (False, 16)]:
                history._collect(self.settings, worker, DAY, "breadth", job.MIN_DATE, history.OLD_END,
                                 10_444, dedicated=dedicated)
                self.assertEqual(run.call_args.kwargs, dict(max_calls=expected, queued_reserve=10_444))
            worker.calls = 90
            with self.assertRaises(budget.Paused):
                history._collect(self.settings, worker, DAY, "breadth", job.MIN_DATE, history.OLD_END,
                                 10_444, dedicated=True)
            self.assertEqual(run.call_count, 2)

    def test_breadth_rectangles_do_not_rebill_covered_or_rechecked_sessions(self):
        sessions = ["2024-01-04", "2024-01-05", "2024-01-08", "2024-01-09", "2024-01-10"]
        a, b, c, d, e = sessions
        codes = [f"88{i:04}.TI" for i in range(67)]
        pending = {code: {a, b, d, e} for code in codes}
        pending[codes[-1]] = {a, c}
        pending[codes[-2]] = {b, c, d}
        crosscheck = {c: {codes[0]: "prior"}}
        wanted = {(code, day) for code, days in pending.items() for day in days} | {(codes[0], c)}
        for generator in ("breadth", "amounts"):
            actual = []
            if generator == "breadth":
                tasks = history.members._breadth_tasks(pending, crosscheck, sessions)
                for chunk, span, expected, evidence in tasks:
                    self.assertLessEqual(len(chunk), 64)
                    charged = [(code, day) for code in chunk for day in sessions if span[0] <= day <= span[-1]]
                    self.assertEqual(set(charged), expected)
                    if evidence:
                        self.assertEqual((span, evidence), ([c], crosscheck[c]))
                    actual.extend(charged)
            else:
                for span, chunk in history.amounts._batches(sessions, {key: 1 for key in wanted}):
                    actual.extend((code, day) for code in chunk for day in sessions if span[0] <= day <= span[-1])
            self.assertEqual(len(actual), len(wanted))
            self.assertEqual(set(actual), wanted)

    def test_simulated_breadth_requests_respect_gaps_and_weekend_and_charge_only_missing(self):
        days = ["2024-01-04", "2024-01-05", "2024-01-08", "2024-01-09"]
        other = "885002.TI"
        catalog = {c: dict(start_date=days[0], end_date=None) for c in (CODE, other)}
        prior = [dict(index_code=CODE, trade_date=days[1], status="verified"),
                 dict(index_code=other, trade_date=days[0], status="source_gap")]
        seen = []

        def response(endpoint, params):
            self.assertEqual(endpoint, "date_sequence")
            actual = [(c, d) for c in params["codes"].split(",") for d in days
                      if params["startdate"] <= d <= params["enddate"]]
            seen.extend(actual)
            return dict(errorcode=0, dataVol=3 * len(actual), tables=[])

        self.provider.client.request.side_effect = response
        bounded = budget.HistoryProvider(self.provider, budget.Limits(), datetime.now(job.CHINA), DAY)
        summary = dict(calls=0, billed_cells=0, published=0, gaps=0)
        with patch.object(history.members, "_breadth_query", return_value=prior):
            history.members._collect_breadth_month(self.settings, bounded, days, catalog,
                                                   summary, 16, None, 1000, False)
        expected = {(c, d) for c in catalog for d in days} - {(CODE, days[1]), (other, days[0])}
        self.assertEqual((set(seen), len(seen)), (expected, len(expected)))
        self.assertEqual(bounded.charged["basic"], 3 * len(expected))
        self.assertEqual((bounded.quota_checks, bounded.calls), (3, 3))
        self.assertEqual((summary["published"], summary["gaps"]), (0, 7))
