from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import pandas as pd

from quant_core import after_close as job, after_close_audit as audit, closing_monthly as month
from quant_core.request_control import RequestController, RequestPolicy, MarketModulePolicy


class ClosingArchiveTests(TestCase):
    def test_automation_requires_authorized_strategy_and_does_not_disable_updates(self):
        from quant_core import strategy_registry as registry

        day = "2026-12-11"
        spec = dict(id="low_amount_closing_v1", name="example", view_kind="closing_picks",
                    status="active", auto_run=True, admission="observation")
        with TemporaryDirectory() as tmp, patch.object(registry, "REGISTRY_PATH", Path(tmp) / "test.json"):
            for version, overrides, enabled in [
                ("strategy_registry_v1", {}, False),
                ("strategy_registry_v2", {}, True),
                ("strategy_registry_v2", {"auto_run": False}, False),
                ("strategy_registry_v2", {"auto_run": "false"}, None),
                ("strategy_registry_v2", {"admission": "blocked"}, None),
                ("strategy_registry_v2", {"status": "paused"}, None),
            ]:
                registry.REGISTRY_PATH.write_text(json.dumps(dict(kind=version, strategies=[spec | overrides])))
                report = dict(day=day, issues=[])
                ranked = {p: dict(days={day: {}}) for p in ("main_chinext", "shsz")}
                with (
                    patch.object(job.closing_update, "run") as prices,
                    patch.object(job.closing_update, "latest", return_value=dict(days={day: {}})),
                    patch.object(job.closing_selection, "publish_pools", return_value=ranked) as rank,
                    patch.object(job.stock_names, "publish_names"),
                    patch.object(job.auction_after_close, "run", return_value={}) as auction,
                    patch.object(job.opening_auction, "releases", return_value={}),
                    patch.object(job.minute_catalog, "partitions", return_value=[]),
                ):
                    job.stocks(None, report, dict(through=day, dates=[]), {}, None)
                prices.assert_called_once()
                auction.assert_called_once()
                self.assertIs(report["signals_auto_run"], enabled)
                self.assertEqual(rank.call_count, int(bool(enabled)))
                self.assertEqual(bool(report["signals"]), bool(enabled))
                self.assertEqual(bool(report["issues"]), enabled is None)

    def test_first_report_and_old_day_pointer_roundtrip(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = SimpleNamespace(warehouse=root, data_root=root.parent, reports=root/"reports")
            self.assertFalse(audit.latest(settings))
            first = {"kind":audit.KIND, "day":"2026-12-10"}
            self.assertEqual(job.save_report(settings, first), first)
            second = first | {"day":"2026-12-11"}
            self.assertEqual(job.save_report(settings, second), second)
            self.assertTrue((settings.reports/audit.KIND/"days"/"2026-12-10.json").is_file())

    def test_backfill_stops_at_reserve_and_does_not_restart_on_same_signal(self):
        provider = SimpleNamespace(limits=SimpleNamespace(max_calls=160), calls=0)
        stopped = dict(status="quota_reserve", published=18, calls=18, billed_cells=7800)
        with patch.object(job.ths_history.members, "run_members", return_value=stopped) as fetch:
            result = job.ths_history._collect(None, provider, "2026-12-11", "members", job.HISTORY, "2026-12-11", 0)
            fetch.assert_called_once_with(None, provider, job.HISTORY, "2026-12-11", kind="both",
                                          max_calls=128, queued_reserve=0)
            self.assertEqual(result, stopped)

    def test_verified_indices_resume_independently_of_strict_minute_status(self):
        day = "2026-12-11"
        gate = dict(ready=False, day=day, pending=["1分钟线"])
        for backfill, accepted in [(True, True), (False, True), (True, False)]:
            report = dict(day=day, days={}, admission=gate, issues=[], backfill={})
            saved = dict(status="checkpoint", stages={"member_history": {"published": 2}},
                         receipt={"sha256": "receipt"})
            with (patch.object(job, "ThsIndexProvider"),
                  patch.object(job, "_index_day", return_value=dict(ok=accepted)),
                  patch.object(job.ths_history, "run_locked", return_value=saved) as history):
                job.indices(None, report, {"dates": [day]}, datetime.now(job.CHINA), None, backfill)
            self.assertEqual(history.call_count, int(backfill and accepted))
            self.assertFalse(report["admission"]["ready"])
            if history.called:
                self.assertEqual(report["ths_history"]["receipt"], saved["receipt"])
                self.assertEqual(report["backfill"], saved["stages"])

    def test_missing_sessions_do_not_fetch_a_blocked_domain(self):
        old = "2026-11-26"
        report = dict(calendar={"lhb":dict(absent=[old]), "opening_auction":dict(absent=[old])}, issues=[])
        with (patch.object(job.lhb_daily, "update_day", return_value={"state":"accepted"}) as lhb,
              patch("quant_core.ifind_auction_job.run") as auction):
            self.assertTrue(job.repair_missing_sessions(None, report, eligible={"lhb"}))
            lhb.assert_called_once()
            auction.assert_not_called()
            self.assertEqual(report["issues"][0]["domain"], "opening_auction")

    def test_protect_budget_for_close_but_do_not_block_production_requests(self):
        with TemporaryDirectory() as tmp:
            settings = SimpleNamespace(state=Path(tmp))
            shared = MarketModulePolicy(daily_budget_bytes=512 * 1024**2)
            history = RequestController(settings, policy=RequestPolicy(), account_policy=shared, admission_until=1e12)
            close = RequestController(settings, policy=RequestPolicy(), account_policy=shared)
            with history._connection() as db:
                self.assertFalse(history._fits_daily_budget(db,"2026-12-11","stock_minute",0))
                self.assertTrue(close._fits_daily_budget(db,"2026-12-11","stock_minute",0))

    def test_legacy_dates_repair_only_unregistered_partitions(self):
        old = "2026-11-26"
        report = dict(calendar={"lhb":dict(absent=[old]),"opening_auction":dict(absent=[old]),
                                "minute_bars":dict(absent=[old])},issues=[])
        with patch.object(job.lhb_daily,"update_day",return_value={"state":"accepted"}) as lhb, \
                patch("quant_core.ifind_auction_job.run",return_value={"added":1}) as auction:
            self.assertTrue(job.repair_missing_sessions(None, report))
            self.assertEqual(report["issues"], [])
            lhb.assert_called_once_with(None, old)
            auction.assert_called_once_with(None, old, old, max_days=1)

    def test_month_boundary_and_exchange_calendar(self):
        task = dict(tracking_from="2026-11-01", dates=["2026-11-27", "2026-11-30", "2026-12-01"])
        self.assertEqual(list(month.month_windows(task, ["2026-12-02"])),
                         [("2026-11", task["dates"][:2], task["dates"])])
        self.assertEqual(list(month.month_windows(task, ["2026-11-29", "2026-12-02"])), [])

    def test_return_uses_real_sessions_and_quarantines_mismatch(self):
        days = pd.bdate_range("2026-11-23", periods=10)
        df = pd.DataFrame(dict(trade_date=days, stock_code="000001.SZ", identity_warning=False,
                               volume_shares=1, is_suspended=False, open_post=range(10, 20), close_post=range(10, 20)))
        for c in month.OHLC:
            df[c] = df.open_post
        witness = df.set_index(["stock_code", "trade_date"])[month.OHLC].copy()
        out, count = month.add_labels(df, days, "2026-11", witness)
        self.assertEqual(count, 0)
        self.assertAlmostEqual(out.iloc[0].return_5d, 16/11 - 1)
        self.assertTrue(out.return_10d.isna().all())
        self.assertTrue(out.exit_date_20d.isna().all())
        df.loc[6,"is_suspended"] = True
        df.loc[7,"open_post"] = 88
        out, count = month.add_labels(df, days, "2026-11", witness)
        self.assertEqual(count, 1)
        self.assertTrue(out.return_5d.iloc[:2].isna().all())

    def test_retry_only_transient_and_missing_minutes(self):
        def part(reason):
            return {"statistics": {"plain": {"coverage": {reason:1}}}}
        self.assertTrue(audit.minute_needs_retry(None))
        self.assertTrue(audit.minute_needs_retry(part("request_failed")))
        self.assertFalse(audit.minute_needs_retry(part("daily_price_difference")))
        self.assertFalse(audit.minute_needs_retry(part("suspended_zero_bars")))

    def test_failure_is_local_and_does_not_expose_payload(self):
        report = {"issues":[]}
        def fail():
            raise ValueError("transport failure:password")
        self.assertIsNone(job.checked(report,"lhb","2026-12-09",fail))
        self.assertEqual(job.checked(report,"daily","2026-12-09",lambda: 5),5)
        self.assertNotIn("password", str(report))

    def test_missing_old_ths_snapshot_never_replaced_with_today(self):
        day = "2026-12-01"
        rows = [dict(directory_date="2026-11-30", all_fields=True, status="verified", index_code="a")]
        members = {key:dict(all_16_registered=True, observed=16, expected=16) for key in audit.MEMBERS}
        with patch.object(audit.data_api, "read_ths_index_ranking", return_value=rows), \
                patch.object(audit.data_api, "ths_index_member_coverage", return_value=members):
            self.assertFalse(audit.index_check(None, day)["ok"])
            rows[0]["directory_date"] = day
            self.assertTrue(audit.index_check(None, day)["ok"])
            members["block_members"]["observed"] = 15
            self.assertFalse(audit.index_check(None, day)["ok"])
