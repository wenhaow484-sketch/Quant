from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_minute_conflicts as fixtures
from quant_core import minute_conflicts, minute_traded_ohlc as traded
from quant_core.infra.artifacts import file_reference
from quant_core.infra.database import memory_database
from quant_core.infra.hashing import fingerprint
from quant_core.infra.publication import PublicationReader, write_object
from quant_core.minute_catalog import partitions
from quant_core.minute_source import KIND, PRICE


class TradedOHLC(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ConflictTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.s, self.day = self.fixture.s, self.fixture.day
        self.reader = PublicationReader(self.s)
        self.last = "2020-06-11"
        self.folder = self.s.reports / KIND / "traded_ohlc_v1"

    def audit(self, end=None, **kwargs):
        return minute_conflicts.audit(self.s, self.day, end or self.day, write=True, **kwargs)["report"]

    def test_preview_then_publish_replay_and_verify_without_touching_catalog(self):
        self.fixture.make_day()
        original = partitions(self.s, self.day, self.day)
        report = self.audit()
        args = self.s, report["sha256"]
        preview = traded.derive(*args, details=True)
        self.assertFalse(self.folder.exists())
        self.assertFalse(preview["research_ready"])
        self.assertFalse(preview["replaces_minutes"])
        self.assertEqual(preview["summary"]["count_evidence"], {traded.PAIRED: 1})
        plain, post = preview["rows"]
        self.assertEqual(plain["original_open"], 11)
        self.assertEqual(plain["traded_open"], 10)
        self.assertEqual(plain["delta_open"], -1)
        self.assertEqual(post["traded_open"], 20.00005)
        self.assertEqual(post["leading_empty_minutes"], 2)
        self.assertTrue(post["independent_review_required"])
        self.assertIsNone(plain["ifind_count_receipt_sha256"])
        with self.assertRaisesRegex(ValueError, "missing_traded_ohlc_version"):
            traded.derive(*args, verify=True)
        first = traded.derive(*args, write=True)
        again = traded.derive(*args, write=True)
        checked = traded.derive(*args, verify=True)
        self.assertEqual(first["version"], preview["version"])
        self.assertEqual(first["manifest"], again["manifest"])
        self.assertEqual(again, checked)
        self.assertEqual(self.reader.json(first["manifest"])["inputs"]["conflict_report"], report)
        self.assertTrue(again["reused"])
        self.assertEqual(original, partitions(self.s, self.day, self.day))

    def test_closing_counterexample_and_missing_batch_remain_null_on_both_sides(self):
        def change(a, frame):
            if a == "plain":
                frame.loc[239, PRICE] = 10.5

        def no_conflict(a, frame):
            frame.loc[:1, PRICE] = 10.0

        self.fixture.make_day(change=change)
        self.fixture.make_day(self.last, missing_post=True, change=no_conflict)
        result = traded.derive(self.s, self.audit(self.last)["sha256"], write=True, details=True)
        self.assertEqual(result["summary"]["quarantined"], 2)
        self.assertEqual(result["summary"]["aggregated"], 0)
        self.assertEqual(result["summary"]["categories"], {"close_difference": 1, "other_gap": 1})
        self.assertIn("post.missing_minute_receipt", result["rows"][-1]["reasons"])
        self.assertEqual(result["rows"][0]["category"], "close_difference")
        for row in result["rows"]:
            for k in PRICE:
                self.assertIsNone(row["traded_" + k])
                self.assertIsNone(row["delta_" + k])
        with memory_database() as db:
            counts = db.execute(
                """select count(*), count(traded_open), count(delta_close), count(original_open)
                   from read_parquet(?)""", [str(self.reader.file(result["data"]))],
            ).fetchone()
        self.assertEqual(counts, (4, 0, 0, 3))

    def test_mismatched_activity_is_not_derived_even_when_daily_totals_match(self):
        def change(a, frame):
            if a == "post":
                frame.loc[20, "num_trades"] += 1
                frame.loc[21, "num_trades"] -= 1

        self.fixture.make_day(change=change)
        preview = traded.derive(self.s, self.audit()["sha256"], details=True)
        self.assertEqual(preview["summary"]["quarantined"], 1)
        self.assertTrue(all(r["traded_close"] is None for r in preview["rows"]))
        self.assertIn("minute_trade_counts_differ", preview["rows"][0]["reasons"])

    def test_rehashed_false_advice_cannot_override_raw(self):
        self.fixture.make_day()
        ref = self.audit()
        report = self.reader.json(ref)
        day = report["days"][0]
        path = self.reader.file(day["manifest"])
        values = json.loads(path.read_bytes())
        values.pop("payload_sha256")
        values["evidence"]["rows"][0]["suggested_daily_ohlc"]["plain"]["high"] = 1000
        values["payload_sha256"] = fingerprint(values)
        path.write_text(json.dumps(values), encoding="utf-8")
        day["manifest"] = file_reference(self.s, path)
        forged = write_object(self.s, self.reader.file(ref).parent, report)
        with self.assertRaisesRegex(ValueError, "does_not_replay"):
            traded.derive(self.s, forged["sha256"], write=True)
        self.assertFalse(self.folder.exists())

    def test_stale_and_incomplete_reports_rejected(self):
        self.fixture.make_day()
        old = self.audit(self.last)
        self.fixture.make_day(self.last)
        with self.assertRaisesRegex(ValueError, "stale_conflict"):
            traded.derive(self.s, old["sha256"], write=True)
        # The first checkpoint is reusable and does not consume the new-day budget.
        self.fixture.make_day("2020-06-12")
        with self.assertRaisesRegex(ValueError, "incomplete_conflict"):
            traded.derive(self.s, self.audit("2020-06-12", max_days=1)["sha256"], write=True)
        self.assertFalse(self.folder.exists())

    def test_stale_input_after_replay_leaves_no_manifest(self):
        self.fixture.make_day()
        report = self.audit()
        parts = partitions(self.s, self.day, self.day)
        with patch.object(traded, "partitions", side_effect=[parts, []]):
            with self.assertRaisesRegex(ValueError, "catalog_changed"):
                traded.derive(self.s, report["sha256"], write=True)
        self.assertFalse(list(self.folder.rglob("manifest.json")))

    def test_changed_original_or_saved_output_rejected(self):
        record = self.fixture.make_day()
        digest = self.audit()["sha256"]
        output = traded.derive(self.s, digest, write=True)
        parquet = self.reader.file(output["data"])
        parquet.write_bytes(b"broken isolated output")
        with self.assertRaises(ValueError):
            traded.derive(self.s, digest, write=True)
        self.assertEqual(parquet.read_bytes(), b"broken isolated output")
        original = self.reader.json(record["inputs"]["raw"]["plain"][0])
        self.reader.file(original["data"]).write_bytes(b"broken isolated input")
        with self.assertRaises(ValueError):
            traded.derive(self.s, digest, verify=True)

    def test_independent_receipt_must_bind_code_day_and_exact_integer_count(self):
        self.fixture.make_day()
        evidence = self.reader.json(self.reader.json(self.audit())["days"][0]["manifest"])["evidence"]
        row = evidence["rows"][0]
        side = row["adjustments"]["plain"]
        count, code = side["sum_trades"], row["stock_code"]
        side["existing_review"] = dict(daily_trades=count, method="first_traded_minute")
        table = dict(thscode=code, table={traded.COUNT: [count]})
        doc = dict(endpoint="basic_data_service", observed_at="2020-07-01T07:00:00+00:00",
                   query=dict(codes=code, indipara=[dict(indicator=traded.COUNT, indiparams=[self.day])]),
                   result=dict(errorcode=0, tables=[table]))
        rec = dict(stock_code=code, security_id=row["security_id"], daily_trades=count, ifind_daily_trades=count,
                   raw=side["source"]["receipt"], reasons=[])
        folder = self.s.raw / "test-count"
        parent = side["source"]["receipt"]

        def bind(receipt):
            ref = write_object(self.s, folder, receipt)
            group = dict(day=self.day, parent=parent, records=[rec], receipts=dict(basic_data_service=ref))
            comparison = write_object(self.s, folder, dict(days=[group]))
            evidence["opening_review"] = dict(parent=parent, comparison=comparison)
            return ref

        ref = bind(doc)
        self.assertEqual(traded._count_proof(self.reader, evidence, row), ref)
        for kind in ("date", "duplicate", "count"):
            broken = deepcopy(doc)
            if kind == "date":
                broken["query"]["indipara"][0]["indiparams"] = [self.last]
            elif kind == "duplicate":
                broken["result"]["tables"].append(table)
            else:
                broken["result"]["tables"][0]["table"][traded.COUNT] = [count + 1]
            bind(broken)
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                traded._count_proof(self.reader, evidence, row)

    def test_report_checksum_and_cli_gate(self):
        self.fixture.make_day()
        ref = self.audit()
        self.reader.file(ref).write_bytes(b"{}")
        with self.assertRaises(ValueError):
            traded.derive(self.s, ref["sha256"])
        with self.assertRaisesRegex(ValueError, "invalid_conflict_report_sha256"):
            traded.derive(self.s, "../relative")
        script = Path(__file__).resolve().parents[1] / "scripts/minute_traded_ohlc.py"
        result = subprocess.run([sys.executable, "-B", str(script), "--report-sha256", ref["sha256"],
                                 "--wri"], capture_output=True)
        self.assertEqual(result.returncode, 2, result.stderr)
