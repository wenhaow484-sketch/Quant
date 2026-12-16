from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core import minute_conflicts as conflicts
from quant_core.infra.artifacts import file_reference, json_new
from quant_core.infra.database import memory_database
from quant_core.infra.parquet import parquet_new
from quant_core.infra.publication import PublicationReader
from quant_core.minute_catalog import index_day, partitions
from quant_core.minute_opening import session
from quant_core.minute_quality import publish_day
from quant_core.minute_source import DAILY_POST, METHODS, PATHS, PRICE, parameters


class ConflictTest(unittest.TestCase):
    day = "2020-06-10"
    code = "000001.SZ"

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.s = SimpleNamespace(warehouse=root, reports=root / "reports", raw=root / "raw",
                                 state=root / "state", core=root / "core")

    def receipt(self, method, frame, day, *, old=False):
        monthly = method == DAILY_POST
        args = parameters(method, [self.code], "2020-06-01" if monthly else day, "2020-06-30" if monthly else day)
        path = self.s.raw / day / (method + ".parquet")
        parquet_new(frame, path)
        size = path.stat().st_size
        data = file_reference(self.s, path)
        doc = dict(method=method, params=args, data=data, wire=data, wire_bytes=size, rows=len(frame),
                   observed_at="2020-07-01T07:00:00+00:00", metrics=dict(http_calls=1, response_body_bytes=size),
                   response=dict(http_status=200, endpoint="/api" + PATHS[method]))
        if not old:
            doc["missing_fields"] = []
        json_new(path.with_suffix(".json"), doc)
        return file_reference(self.s, path.with_suffix(".json"))

    def make_day(self, day=day, *, change=None, old=False, missing_post=False):
        clock = session(day)
        raw = {}
        for a, method in METHODS.items():
            if missing_post and a == "post":
                raw[a] = []
                continue
            value = 10.0 if a == "plain" else 20.00005
            frame = pd.DataFrame(dict(symbol=self.code, minute=clock.strftime("%H%M%S"),
                                      datetime=clock.strftime("%Y-%m-%d %H:%M:%S"), date=day.replace("-", ""),
                                      volume=100.0 if a == "plain" else 50.25, amount=1000., num_trades=2.,
                                      **dict.fromkeys(PRICE, value)))
            frame.loc[:1, PRICE] = value + 1.0
            frame.loc[:1, conflicts.SIZES] = 0.0
            if change:
                change(a, frame)
            raw[a] = [self.receipt(method, frame, day, old=old)]
        actual = pd.DataFrame([dict(stock_code=self.code, security_id="original", trade_date=day,
                                    is_suspended=False, identity_warning=False, units_verified=True,
                                    volume_shares=23800., amount_cny=238000., open_post=20., close_post=20.,
                                    **dict.fromkeys(PRICE, 10.0))])
        path = self.s.raw / day / "daily.parquet"
        parquet_new(actual, path)
        daily = file_reference(self.s, path)
        source = dict(kind="history", daily=daily, identity=daily, calendar=[day])
        post = pd.DataFrame([dict(symbol=self.code, date=day.replace("-", ""), **dict.fromkeys(PRICE, 20.))])
        comparison = self.receipt(DAILY_POST, post, day, old=old)
        failed = dict(plain=[], post=[self.code] if missing_post else [])
        ref, record = publish_day(self.s, day, source, actual, raw, [comparison], failed)
        index_day(self.s, ref, record)
        return record

    def read(self, **kwargs):
        return conflicts.audit(self.s, self.day, self.day, details=True, **kwargs)

    def test_dual_adjustment_candidate_is_not_approved(self):
        self.make_day(old=True)
        before = partitions(self.s, self.day, self.day)
        result = self.read()
        self.assertFalse(self.s.reports.exists())
        self.assertEqual(before, partitions(self.s, self.day, self.day))
        self.assertFalse(result["research_ready"])
        self.assertEqual(result["summary"]["security_days"], 1)
        self.assertEqual(result["summary"]["price_conflicts"], 1)
        row, = result["rows"]
        self.assertEqual(row["decision"], "needs_independent_review")
        self.assertEqual(row["category"], "leading_empty_quotes")
        self.assertEqual(row["raw_minute_count_differences"], 0)
        self.assertEqual(row["raw_minute_amount_differences"], 0)
        self.assertEqual(row["suggested_daily_ohlc"]["post"]["close"], 20.00005)
        for a, item in row["adjustments"].items():
            self.assertEqual(item["status"], "daily_price_difference")
            self.assertEqual(item["leading_empty_minutes"], 2)
            self.assertEqual(item["first_traded_at"], self.day + " 09:33:00")
            self.assertEqual(item["source"]["observed_at"], "2020-07-01T07:00:00+00:00")
            self.assertEqual(item["suffix_ohlc"], item["traded_ohlc"])
            self.assertEqual(item["traded_ohlc"], row["suggested_daily_ohlc"][a])
            self.assertAlmostEqual(item["delta"]["open"], -1.)

    def test_closing_conflict_and_plain_tolerance_do_not_get_a_suggestion(self):
        def change(a, frame):
            if a == "plain":
                frame.loc[239, PRICE] = 10.000002

        self.make_day(change=change)
        row, = self.read()["rows"]
        self.assertEqual(row["category"], "close_difference")
        self.assertIn("close", row["adjustments"]["plain"]["remaining_differences"])
        self.assertEqual(row["adjustments"]["post"]["remaining_differences"], [])
        self.assertIsNone(row["suggested_daily_ohlc"])

    def test_quantity_trade_count_and_late_empty_quotes_block(self):
        def change(a, frame):
            if a == "plain":
                frame.loc[10, "volume"] += 1
                frame.loc[20, "amount"] -= 10
            else:
                frame.loc[11, "num_trades"] += 1
                frame.loc[12, "num_trades"] -= 1
                frame.loc[22, PRICE] = 40
                frame.loc[22, conflicts.SIZES] = 0

        self.make_day(change=change)
        row, = self.read()["rows"]
        self.assertEqual(row["category"], "other_difference")
        self.assertIsNone(row["suggested_daily_ohlc"])
        self.assertIn("plain.daily_quantity_difference", row["reasons"])
        self.assertIn("post.later_empty_quotes_affect_ohlc", row["reasons"])
        self.assertIn("native_minute_amounts_differ", row["reasons"])
        self.assertEqual(row["raw_minute_count_differences"], 3)
        self.assertEqual(row["first_count_or_amount_difference"]["bar_time"], self.day + " 09:42:00")

    def test_missing_peer_retains_both_statuses(self):
        self.make_day(missing_post=True)
        row, = self.read()["rows"]
        self.assertEqual(row["decision"], "quarantined")
        self.assertEqual(row["price_conflicts"], ["plain"])
        self.assertEqual(row["adjustments"]["post"]["status"], "request_failed")
        self.assertIn("post.missing_minute_receipt", row["reasons"])
        self.assertIsNone(row["suggested_daily_ohlc"])

    def test_wrong_minute_label_is_not_hidden_by_240_rows(self):
        def change(a, frame):
            if a == "post":
                frame.loc[0, "minute"] = "093200"

        self.make_day(change=change)
        row, = self.read()["rows"]
        self.assertEqual(row["adjustments"]["post"]["raw_rows"], 240)
        self.assertIn("post.invalid_minutes", row["reasons"])
        self.assertIsNone(row["suggested_daily_ohlc"])

    def test_receipt_scope_and_authenticity(self):
        record = self.make_day()
        reader = PublicationReader(self.s)
        ref = record["inputs"]["raw"]["plain"][0]
        receipt = reader.json(ref)
        with memory_database() as db:
            for edit in [dict(observed_at=self.day + "T14:59:59+08:00"), dict(method=METHODS["post"]),
                         dict(params=receipt["params"] | dict(start_date="20200611", end_date="20200611")),
                         dict(rows=1), dict(wire_bytes=10)]:
                with self.subTest(edit=edit), self.assertRaises(ValueError):
                    conflicts._read_batch(db, reader, record, ref, receipt | edit, METHODS["plain"], {self.code})
            bad = deepcopy(record)
            bad["inputs"]["raw"]["plain"].append(ref)
            with self.assertRaisesRegex(ValueError, "duplicate_receipt"):
                conflicts._sources(db, reader, bad, {self.code})
        reader.file(receipt["wire"]).write_bytes(b"changed test data")
        with self.assertRaises(ValueError):
            self.read(write=True)
        self.assertFalse(list(self.s.reports.rglob("manifest.json")))

    def test_restart_and_checkpoint_integrity(self):
        self.make_day()
        last = "2020-06-11"
        self.make_day(last)
        initial = partitions(self.s, self.day, last)
        args = dict(write=True, max_days=1)
        first = conflicts.audit(self.s, self.day, last, **args)
        self.assertEqual(first["next_day"], last)
        self.assertEqual(first["summary"]["security_days"], 1)
        second = conflicts.audit(self.s, self.day, last, **args)
        self.assertEqual(second["reviewed_days"], 2)
        self.assertEqual(second["reused_days"], 1)
        self.assertIsNone(second["next_day"])
        with patch.object(conflicts, "_measure_day", side_effect=AssertionError):
            third = conflicts.audit(self.s, self.day, last, **args)
        self.assertEqual(third["reused_days"], 2)
        self.assertEqual(third["report"], second["report"])
        self.assertEqual(initial, partitions(self.s, self.day, last))
        file = PublicationReader(self.s).file(first["days"][0]["manifest"])
        value = json.loads(file.read_bytes())
        value["evidence"]["rows"][0]["suggested_daily_ohlc"]["plain"]["close"] = 300.
        file.write_text(json.dumps(value), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "invalid_checkpoint"):
            self.read(write=True)

    def test_bad_catalog_and_unexpected_date_change_are_rejected(self):
        self.make_day()
        part, = partitions(self.s, self.day, self.day)
        with patch.object(conflicts, "partitions", return_value=[part | dict(version="0" * 64)]):
            with self.assertRaisesRegex(ValueError, "manifest_mismatch"):
                self.read()
        with patch.object(conflicts, "partitions", side_effect=[[part], []]):
            with self.assertRaisesRegex(ValueError, "catalog_changed"):
                self.read()

    def test_changed_input_cannot_be_silently_reused(self):
        record = self.make_day()
        self.read(write=True)
        reader = PublicationReader(self.s)
        receipt = reader.json(record["inputs"]["raw"]["post"][0])
        reader.file(receipt["data"]).write_bytes(b"truncated test minute batch")
        with self.assertRaises(ValueError):
            self.read(write=True)

    def test_cli_rejects_implicit_or_abbreviated_write(self):
        script = Path(__file__).resolve().parents[1] / "scripts/minute_conflicts.py"
        for flags in (["--month", "2020-06", "--wri"], ["--from", self.day],
                      ["--month", "2020-06", "--through", self.day]):
            process = subprocess.run([sys.executable, "-B", str(script), *flags], capture_output=True)
            self.assertEqual(process.returncode, 2, process.stderr)
