"""Isolated, deterministic samples. No credential lookups or HTTP calls."""

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from quant_core import notice_evidence as notices
from quant_core import notice_evidence_response as responses
from quant_core import notice_evidence_scope as scope
from quant_core import notice_evidence_transport as wire

NOW = datetime.fromisoformat("2026-12-16T03:00:00+08:00")


def record(i):
    q = scope.query(i)
    return dict(
        reportDate=q["endrDate"],
        thscode=q["codes"],
        secName="样本",
        ctime="2026-11-03 09:10:01",
        reportTitle="关于三季度报告的更正公告（含附件说明）",
        seq="001233456789",
    )


def quota(usage=0):
    return dict(errorcode=0, tables=dict(noticeData=dict(limit=1_000_000, usage=usage)))


class ScopeTests(TestCase):
    def test_exact_single_code_and_top_level_dates(self):
        requests = [scope.query(i) for i in range(20)]
        self.assertEqual(len({q["codes"] for q in requests}), 20)
        self.assertEqual([q["codes"] for q in requests[:3]], ["002481.SZ", "688017.SH", "688338.SH"])
        self.assertEqual(sum(e[-1] for e in scope.EVENTS), 9)
        for i, q in enumerate(requests):
            self.assertEqual(set(q), {"codes", "beginrDate", "endrDate", "outputpara"})
            self.assertRegex(q["codes"], r"^\d{6}\.(SH|SZ)$")
            self.assertNotIn("url", q["outputpara"].lower())
            dt = date.fromisoformat(q["endrDate"]) - date.fromisoformat(q["beginrDate"])
            self.assertTrue(0 <= dt.days <= 4)
            if i < 3:
                self.assertEqual((q["beginrDate"], q["endrDate"]), ("2026-11-03",) * 2)
        for invalid in (20, -1, True, 0.1):
            with self.assertRaisesRegex(ValueError, "request_index"):
                scope.query(invalid)

    def test_metadata_forms_no_truncation_or_sequence_coercion(self):
        r = record(0)
        for table in ([r], r, {k: [v] for k, v in r.items()}, [list(r.values())]):
            payload = dict(errorcode=0, tables=[dict(table=table)], datatype=[dict(itemid=k) for k in r])
            parsed = responses.parse(payload, 0)
            self.assertEqual(parsed["rows"], [r | dict(ctime_precision="second", pit_verified=False)])
        self.assertEqual(responses.parse(dict(errorcode=-4001), 0)["status"], "no_data")
        self.assertEqual(responses.parse(dict(errorcode=0, tables=[]), 0)["rows"], [])

    def test_reject_code_or_date_leak_malformed_columns_and_links(self):
        for mismatch in [
            dict(thscode="000001.SZ"),
            dict(reportDate="2026-11-04"),
            dict(pdfURL="https://example.invalid"),
            dict(reportTitle=""),
            dict(content="原文"),
        ]:
            with self.assertRaises(ValueError):
                responses.parse(dict(errorcode=0, tables=[record(0) | mismatch]), 0)
        with self.assertRaisesRegex(ValueError, "unequal"):
            responses.parse(dict(errorcode=0, tables=[dict(table=dict(thscode=["x"], reportDate=[]))]), 0)

    def test_time_precision_never_confers_point_in_time_status(self):
        for stamp, precision in [
            (None, "missing"),
            ("2026-11-03", "date"),
            ("20261103000101", "second"),
            ("2026-11-03 00:00:00", "midnight_ambiguous"),
            ("2026-11-03T09:13", "minute"),
            ("2026-11-03 09:12:00.120", "fraction"),
            ("????", "unknown"),
        ]:
            self.assertEqual(responses.precision(stamp), precision)
        self.assertFalse(notices.LIMITATIONS["pit_verified"] or notices.LIMITATIONS["absence_proven"])


class GuardTests(TestCase):
    def test_reserve_and_pending_local_ledger(self):
        self.assertEqual(wire.quota(quota("799998"), 1, replay_legacy=True)["conservative_remaining"], 200001)
        checked = wire.quota(quota("798000"), 1)
        self.assertEqual(checked["conservative_remaining"], 201000)
        self.assertEqual((checked["unit"], checked["reserved_notices"]), ("notices", 1000))
        with self.assertRaises(ValueError):
            wire.quota(quota(798001), 1)
        for used in (799999, 800000, -1, True, None, 1.5):
            with self.assertRaises(ValueError):
                wire.quota(quota(used), 1)

    def test_avoids_scheduled_and_new_close_and_deadline(self):
        for hour, minute in [(20, 19), (22, 35), (14, 59)]:
            with patch.object(wire, "now", return_value=NOW.replace(hour=hour, minute=minute)):
                with self.assertRaises(wire.ServiceError):
                    wire.Window(3).check()
        with patch.object(wire, "now", side_effect=[NOW, NOW + timedelta(seconds=301)]):
            with self.assertRaises(wire.ServiceError):
                wire.Window(1).check()

    def test_authentication_failure_cannot_reissue_report_request(self):
        with (
            patch.object(wire, "now", return_value=NOW),
            patch.object(wire.Client, "__init__", return_value=None),
            patch.object(wire.Client, "post", side_effect=wire.ServiceError("authentication")) as post,
        ):
            client = wire.OneShot(wire.Window(3))
            client.token = "synthetic"
            with self.assertRaises(wire.ServiceError):
                client.once(0)
            with self.assertRaisesRegex(ValueError, "repeated"):
                client.once(0)
            with self.assertRaises(ValueError):
                client.post("report_query", {}, dict(codes=""))
            self.assertEqual(post.call_count, 1)

    def test_physical_cap_counts_authentication(self):
        with patch.object(wire, "now", return_value=NOW):
            window = wire.Window(1)
            for name in ("get_data_volume", "get_access_token", "get_data_volume", "report_query"):
                window.reserve(name)
            with self.assertRaisesRegex(wire.ServiceError, "http_cap"):
                window.reserve("get_data_volume")
            self.assertEqual((window.calls, window.http), (1, 4))


class LedgerTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.settings = SimpleNamespace(
            warehouse=root, raw=root / "raw", state=root / "state", reports=root / "reports"
        )
        self.seen: list[int] = []
        self.allowance = quota()
        self.reply = lambda i: dict(errorcode=0, tables=[dict(table=[record(i)])], dataVol=1)
        test = self

        class Fake:
            def __init__(self, window):
                self.window = window

            def preflight(self):
                self.window.reserve("get_data_volume")
                return test.allowance

            def once(self, i):
                self.window.reserve("report_query")
                test.assertTrue((notices._folder(test.settings, i) / "attempt.json").exists())
                test.seen.append(i)
                return test.reply(i)

            def close(self):
                pass

        self.gate = dict(day="2026-12-15", ready=True, pending=[])
        self.data = dict(cases=[dict(index=i, query=scope.query(i)) for i in range(20)])
        for p in (
            patch.object(scope, "load", return_value=self.data),
            patch.object(wire, "OneShot", Fake),
            patch.object(wire, "now", return_value=NOW),
            patch.object(notices, "utc_now", return_value=NOW.isoformat()),
            patch.object(notices.ths_history, "admission", return_value=self.gate),
        ):
            p.start()
            self.addCleanup(p.stop)

    def run_once(self, **kw):
        return notices.run(self.settings, write=True, **kw)

    def test_read_only_commands_no_write_and_strict_flags(self):
        self.assertEqual(notices.plan(self.settings)["next_indices"], [0, 1, 2])
        self.assertEqual(notices.verify(self.settings)["entries"], [])
        with self.assertRaisesRegex(ValueError, "explicit_write"):
            notices.run(self.settings, write=1)
        for value in [0, -1, True, 4, 21]:
            with self.assertRaisesRegex(ValueError, "max_calls"):
                self.run_once(max_calls=value)
        self.assertEqual(list(self.settings.warehouse.iterdir()), [])

    def test_first_three_then_explicit_st_and_pinned_historical_replay(self):
        self.assertEqual(self.run_once(stage="st")["blocked_by"], "csmar_first")
        first = self.run_once(max_calls=1)
        self.assertEqual((first["calls"], first["http"]), (1, 2))
        self.assertEqual(first["entries"][0]["rows"][0]["reportTitle"], record(0)["reportTitle"])
        self.assertEqual(self.run_once()["calls"], 2)
        self.assertEqual(self.run_once()["calls"], 0)
        self.assertEqual(self.seen, [0, 1, 2])
        self.assertEqual(self.run_once(stage="st", max_calls=17)["calls"], 17)
        self.assertEqual(self.run_once(stage="st", max_calls=17)["calls"], 0)
        self.assertEqual(self.seen, list(range(20)))
        self.assertEqual(
            notices.verify(self.settings, first["receipt"]["sha256"])["entries"], first["entries"]
        )
        self.assertEqual(notices.verify(self.settings)["summary"]["attempts"], 20)

    def test_no_data_kept_and_no_pit(self):
        self.reply = lambda i: dict(errorcode=-4001, errmsg="no data")
        out = self.run_once()
        self.assertEqual(out["summary"]["statuses"], {"no_data": 3})
        self.assertFalse(out["absence_proven"] or out["research_ready"])
        self.assertEqual(self.run_once()["calls"], 0)

    def test_evidence_metering_and_large_or_unknown_charge_stop(self):
        self.reply = lambda i: dict(errorcode=0, tables=[dict(table=[record(i)])], dataVol=1001)
        out = self.run_once()
        self.assertEqual(out["blocked_by"], "notice_volume_uncertain")
        self.assertEqual(self.seen, [0])
        self.assertEqual(self.run_once()["calls"], 0)
        self.assertEqual(notices.verify(self.settings)["metering"]["billed_notices"], 1001)
        self.assertTrue(notices._overrun(dict(status="observed", data_volume=None, rows=[{}])))

    def test_multiple_notices_bill_individually(self):
        self.reply = lambda i: dict(errorcode=0, tables=[dict(table=[record(i), record(i)])], dataVol=2)
        self.run_once(max_calls=1)
        self.allowance = quota(2)
        self.run_once(max_calls=1)
        meter = notices.verify(self.settings)["metering"]
        self.assertEqual((meter["attempts"], meter["billed_notices"], meter["unknown"]), (2, 4, 0))
        self.assertEqual(meter["consistent_checks"], 1)
        self.assertEqual(meter["bills_equal_row_counts"], 2)

    def test_provider_failure_ends_batch_and_never_resends(self):
        self.reply = lambda i: dict(errorcode=-100, errmsg="error")
        self.assertEqual(self.run_once()["blocked_by"], "provider_error")
        self.assertEqual(self.seen, [0])
        self.run_once()
        self.assertEqual(self.seen, [0, 1])

    def test_crash_between_attempt_and_confirmation_is_uncertain(self):
        def interrupt(i):
            raise KeyboardInterrupt()

        self.reply = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.run_once()
        self.assertEqual(notices.verify(self.settings)["entries"][0]["status"], "uncertain")
        self.assertEqual(notices.plan(self.settings)["next_indices"], [1, 2])
        self.assertEqual(self.seen, [0])

    def test_unexpected_shape_retains_raw_without_fabricating_rows(self):
        self.reply = lambda i: dict(errorcode=0, tables=[dict(table=[[1, 2]])])
        out = self.run_once()
        self.assertEqual(out["blocked_by"], "unparsed")
        entry = out["entries"][0]
        raw = self.settings.warehouse / entry["raw"]["path"]
        self.assertEqual(json.loads(raw.read_bytes())["result"], self.reply(0))
        raw.write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            notices.verify(self.settings)

    def test_missing_request_directory_cannot_reset_an_issued_call(self):
        self.run_once(max_calls=1)
        notices._folder(self.settings, 0).rename(self.settings.warehouse / "synthetic_missing")
        with self.assertRaisesRegex(ValueError, "historical_ledger"):
            self.run_once()
        self.assertEqual(self.seen, [0])

    def test_forbidden_content_not_retained(self):
        self.reply = lambda i: dict(errorcode=0, tables=[dict(pdfURL="https://example.invalid")])
        self.assertEqual(self.run_once()["blocked_by"], "forbidden_response")
        self.assertFalse(self.settings.raw.exists())
        self.assertEqual(self.seen, [0])

    def test_gate_and_quota_stop_before_first_business_request(self):
        self.gate.update(ready=False, pending=["finance"])
        self.assertEqual(self.run_once()["blocked_by"], "closing_pending")
        self.gate.update(ready=True, pending=[])
        self.allowance = quota(800000)
        self.assertEqual(self.run_once()["calls"], 0)
        self.assertEqual(self.seen, [])
        self.assertFalse(notices._folder(self.settings, 0).exists())
