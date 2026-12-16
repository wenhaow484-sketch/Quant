"""采集监控只读契约，合成计划、目录和回执全部在临时仓内。"""
from datetime import datetime, timedelta
from importlib.util import find_spec
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from quant_core.config import load_settings
from quant_core.infra.publication import write_object
from quant_core.request_control import BILLING_TIMEZONE
from quant_core.workbench import collection as monitor


class CollectionMonitorTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        with patch.dict(os.environ, QUANT_DATA_ROOT=temporary.name):
            self.settings = load_settings()
        job = monitor.minute_job
        self.now = datetime(2026, 12, 16, 10, tzinfo=BILLING_TIMEZONE)
        self.folder = job.job_folder(self.settings, job.START, job.END, 512)
        plan = {"from": job.START, "through": job.END, "batch_size": 512, "methods": job.METHODS,
                "days": {"2024-03-14": "a", "2024-03-15": "a", "2024-03-18": "a"}}
        self.write("plan.json", write_object(self.settings, self.folder / "plans", plan))
        self.write("run.json", dict(phase="waiting_for_close", pending=["等待日线"], day="2026-12-16",
                                    updated_at=self.now.isoformat(), next_day="2024-03-15"))
        self.ref = dict(path="report", sha256="abc")
        stats = dict(expected=10, coverage=dict(accepted=7, suspended_no_rows=2, daily_price_difference=1))
        parts = [dict(day=day, ref=self.ref, statistics={k: stats for k in job.METHODS})
                 for day in ("2026-12-15", "2024-03-18")]
        self.startPatch(patch.object(monitor, "_minute_parts", return_value=parts))
        event = dict(phase="day_indexed", day="2024-03-18", manifest=self.ref,
                     updated_at=(self.now - timedelta(hours=2)).isoformat())
        (self.folder / "events.jsonl").write_bytes((json.dumps(event) + "\n").encode()*2 + b'{"phase":')
        self.startPatch(patch.object(job, "run", side_effect=AssertionError("no task launch")))
        self.startPatch(patch.object(job, "build_plan", side_effect=AssertionError("no new plan")))
        self.startPatch(patch("quant_core.request_control.RequestController._connection",
                              side_effect=AssertionError("no writable ledger")))

    def startPatch(self, obj):
        self.addCleanup(obj.stop)
        return obj.start()

    def write(self, name, record):
        (self.folder / name).write_text(json.dumps(record), encoding="utf8")

    def status(self):
        return monitor.collection_status(self.settings, now=self.now)

    def test_history_support_never_rebuilds_when_missing_or_changed(self):
        module = monitor.minute_history_evidence
        with patch.object(module, "_build", side_effect=AssertionError("no replay on refresh")):
            self.assertIsNone(self.status()["history_support"])
            with patch.object(module, "status", side_effect=ValueError("changed")):
                snapshot = self.status()
                self.assertIsNone(snapshot["history_support"])
                self.assertIn("新增分钟跨源证据（ValueError）", snapshot["errors"])
                self.assertEqual(snapshot["history"]["missing"], 2)

    def test_supplement_requires_matching_read_only_history_evidence(self):
        module = monitor.minute_history_supplement
        support = {"receipt": self.ref, "matched": 1}
        row = dict(parent=self.ref, summary={"decisions": {"matched": 1}}, historical_only=True,
                   research_ready=False, executable=False, replaces_minutes=False)
        with patch.object(module, "run", side_effect=AssertionError("no replay on refresh")), \
                patch.object(monitor.minute_history_evidence, "status", return_value=support) as evidence:
            self.assertIsNone(self.status()["history_supplement"])
            with patch.object(module, "status", return_value=row) as status:
                self.assertEqual(self.status()["history_supplement"], row)
                status.assert_called_once_with(self.settings, monitor.HISTORY_SUPPLEMENT)
                for changed in (dict(parent={}), dict(executable=True), dict(research_ready=True),
                                dict(historical_only=False), dict(replaces_minutes=True),
                                dict(summary={"decisions": {"matched": 2}})):
                    status.return_value = row | changed
                    snapshot = self.status()
                    self.assertIsNone(snapshot["history_supplement"])
                    self.assertIn("新增普通分钟观察（ValueError）", snapshot["errors"])
                    self.assertEqual(snapshot["history_support"], support)
                evidence.return_value = None
                status.reset_mock()
                self.assertIsNone(self.status()["history_supplement"])
                status.assert_not_called()

    def test_waiting_uses_frozen_denominator_and_ignores_truncated_event(self):
        def snapshot():
            return {f: f.read_bytes() for f in Path(self.settings.warehouse).rglob("*") if f.is_file()}

        before = snapshot()
        result = self.status()
        self.assertEqual(before, snapshot())
        history = result["history"]
        self.assertEqual((history["registered"], history["expected"], history["missing"]), (1, 3, 2))
        self.assertEqual(history["next_gap"], "2024-03-15")
        self.assertEqual(history["last"][1], "2024-03-18")
        self.assertEqual(history["recent"], 1)
        self.assertIsNone(history["eta"])
        self.assertEqual(result["dates"]["minute_bars"], "2026-12-15")
        self.assertEqual(result["state"]["pending"], ["等待日线"])
        self.assertIsNone(result["state"]["check"])
        self.assertFalse(result["billing"].get("account"))
        self.assertEqual(result["quality"]["plain"]["isolated"], 1)
        self.assertEqual(result["quality"]["plain"]["suspended"], 2)

    def test_eta_tracks_recent_throughput_and_fails_closed_on_stale_or_replaced_catalog(self):
        self.write("run.json", dict(phase="fetching", updated_at=self.now.isoformat()))
        self.assertEqual(self.status()["history"]["eta"], self.now.date() + timedelta(days=14))
        self.write("run.json", dict(phase="fetching", updated_at=(self.now-timedelta(minutes=31)).isoformat()))
        result = self.status()
        self.assertTrue(result["state"]["stale"])
        self.assertIsNone(result["history"]["eta"])
        self.ref["sha256"] = "replaced"
        self.assertIsNone(self.status()["history"]["last"])

    def test_expired_transfer_and_past_check_do_not_imply_permission_or_running(self):
        old = (self.now - timedelta(days=1)).isoformat()
        self.write("run.json", dict(phase="waiting_for_service", category="network_or_timeout",
                                    updated_at=old, next_check_at=old))
        self.write("transfer_admission.json", dict(ready=True, day="2026-12-15", checked_at=old,
                                                   until=self.now.isoformat(), isolated=2))
        result = self.status()
        self.assertTrue(result["state"]["overdue"])
        self.assertIsNone(result["transfer"]["ready"])
        self.assertEqual(result["transfer"]["isolated"], 2)
        self.assertIsNone(result["history"]["eta"])

    def test_broken_plan_preserves_other_sources_and_never_rebuilds(self):
        self.write("plan.json", {"path": "missing", "sha256": "none"})
        result = self.status()
        self.assertEqual(result["history"], {})
        self.assertTrue(any("冻结计划" in msg for msg in result["errors"]))
        self.assertEqual(result["dates"]["minute_bars"], "2026-12-15")

    def test_missing_catalog_does_not_become_zero_registered(self):
        with patch.object(monitor, "_minute_parts", side_effect=FileNotFoundError):
            result = self.status()
        self.assertFalse(result["history"])
        self.assertIsNone(result["dates"]["minute_bars"])
        self.assertTrue(any("分钟登记" in msg for msg in result["errors"]))

    @skipUnless(find_spec("streamlit"), "需要工作台环境")
    def test_transfer_does_not_grant_strict_acceptance_or_force_monitor_reads(self):
        from streamlit.testing.v1 import AppTest
        from ui import collection_monitor as ui

        day = "2026-12-15"
        checks = {key: {"ok": key != "minute_bars"}
                  for key in ("daily", "opening_auction", "minute_bars", "lhb", "ths")}
        report = dict(day=day, admission={"ready": True}, days={day: checks}, issues=[])
        with patch.object(monitor.data_api, "after_close_report", return_value=report), \
                patch.object(ui, "collection_status") as reader, patch("streamlit.html") as html:
            app = AppTest.from_string("from ui.research_data_coverage import _after_close_report\n"
                                      "_after_close_report(None)", default_timeout=20).run()
            self.assertFalse(app.exception)
            self.assertIn("仍有待核", html.call_args.args[0])
            self.assertNotIn("五项通过", html.call_args.args[0])
            reader.assert_not_called()

    @skipUnless(find_spec("streamlit"), "需要工作台环境")
    def test_early_empty_is_not_zero_and_quota_day_is_visible(self):
        from ui.collection_evidence import _roster_lines
        from ui.collection_monitor import _checkpoint

        self.assertEqual(_checkpoint(dict(phase="waiting_quota", day="2026-01-06")),
                         ("额度等待断点", "2026-01-06"))
        self.assertEqual(_checkpoint(dict(phase="fetching", day="2026-01-06")),
                         ("本批日期", "2026-01-06"))
        self.assertEqual(_checkpoint(dict(phase="day_indexed", day="2026-01-06", next_day="2026-01-05")),
                         ("任务断点", "2026-01-05"))
        calls: list[dict] = [
            dict(method="get_trade_list", state="empty", rows=0),
            dict(method="get_suspended_list", state="empty", rows=0),
            dict(method="get_st_list", state="observed", shsz_rows=42)]
        data = dict(counts=dict(comparable=0, previous=40, missing_or_conflicting=40, roster_extras=0),
                    calls=calls)
        details, note = _roster_lines(data)
        self.assertEqual(details.count("空表，状态未知"), 2)
        self.assertIn("风险警示状态沪深 42 行", details)
        self.assertIn("新增名单代码 未知", note)
        self.assertIn("三项可比 0 / 40", note)
        calls[0].update(state="observed", shsz_rows=40)
        self.assertIn("新增名单代码 未知", _roster_lines(data)[1])
        calls[1].update(state="observed", shsz_rows=40)
        self.assertIn("新增名单代码 0", _roster_lines(data)[1])
        self.assertIn("新增名单代码 未知", _roster_lines(data | dict(calls=[]))[1])

    @skipUnless(find_spec("streamlit"), "需要工作台环境")
    def test_views_and_refresh_without_after_close_report(self):
        from streamlit.testing.v1 import AppTest
        from ui import collection_monitor as ui

        snapshot = self.status()
        snapshot["months"] = {"2026-11": dict(through="2026-12-15", rows=10,
                                               labels={"20": dict(valid=7, awaiting=2, unavailable=1)})}
        with patch.object(ui, "collection_status", return_value=snapshot) as reader:
            app = AppTest.from_string("from ui.collection_monitor import render_monitor\n"
                                      "render_monitor(None, {}, {})", default_timeout=20).run()
            self.assertFalse(app.exception)
            self.assertIn("等待日线", app.markdown[0].value)
            app.button(key="monitor_refresh").click().run()
            self.assertEqual(reader.call_count, 2)
            app.radio(key="monitor_view").set_value("质量与标签").run()
            self.assertFalse(app.exception)
            self.assertTrue(any("未到期" in caption.value for caption in app.caption))
            app.radio(key="monitor_view").set_value("巡检记录").run()
            self.assertEqual(reader.call_count, 3)
            self.assertIn("暂无可用", app.caption[0].value)
