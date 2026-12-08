import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from quant_core import ths_index_job as job, ths_index_store as store
from quant_core.config import load_settings


class QuoteClient:
    def __init__(self):
        self.calls = []

    def quota(self):
        return {k: {"limit": 1000000, "remaining": 1000000} for k in ("basic", "market")}

    def quotes(self, codes, first, last):
        self.calls.append((codes, first, last))
        return {"errorcode": 0, "dataVol": 7, "tables": [
            {"thscode": code, "time": [last],
             "table": {"pre_close": [2], "open": [2], "high": [3], "low": [1], "close": [3],
                       "volume": [23], "amt": [None]}} for code in codes]}


class IndexJobsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        with patch.dict(os.environ, {"QUANT_DATA_ROOT": temporary.name}):
            self.settings = load_settings()
        self.code = "885001.TI"
        self.other = "885002.TI"
        self.provider = QuoteClient()

    def directory(self, day, code, group="concept", start=None, end=None):
        raw = store.save_raw(self.settings, "directory", {}, {"identity": code}, day)
        row = dict(index_code=code, name=code, group=group, block_code=None, priority=None,
                   trade_date=day, scope="official", start_date=start, end_date=end)
        store.save_partition(self.settings, "directory", day, raw, [row], store.DIRECTORY_COLUMNS)

    def quote(self, day, close, key=None):
        raw = store.save_raw(self.settings, "quotes", {}, {"close": close}, day)
        row = dict(index_code=self.code, trade_date=day, **dict.fromkeys(store.QUOTE_FIELDS, float(close)),
                   all_fields=True)
        store.save_partition(self.settings, "quotes", key or day, raw, [row], store.QUOTE_COLUMNS)

    def test_missing_official_amount_is_a_partial_and_retry_is_explicit(self):
        d = "2024-01-08"
        out = job._accept_batch(self.settings, self.provider, [self.code], [d], 0)
        self.assertEqual(out["missing_or_partial"], 1)
        self.assertEqual(store.quote_pairs(self.settings, d, d), {(self.code, d)})
        self.assertFalse(store.quote_pairs(self.settings, d, d, complete_only=True))
        summary, = store.quote_coverage(self.settings)
        self.assertEqual((summary["days"], summary["complete_days"]), (1, 0))
        scope = {self.code: {"start_date": d, "end_date": None}}
        self.assertEqual(list(job._tasks(self.settings, scope, [d], False)), [])
        self.assertEqual(list(job._tasks(self.settings, scope, [d], True)), [([d], [self.code])])
        self.assertEqual(store.validate(self.settings)["integrity"], "verified")

    def test_dedup_cross_batch_repair_and_exact_anchor_returns(self):
        self.quote("2023-12-29", 100)
        self.quote("2024-03-01", 109)
        self.quote("2024-03-01", 110, "corrected")
        self.quote("2024-03-15", 120)
        with patch.object(job, "lookback_sessions", return_value=("2024-03-14", "2024-03-01", "2023-12-29")):
            row, = store.read_quotes(self.settings, "2024-03-15")
        self.assertAlmostEqual(row["pct_ytd"], 20)
        self.assertAlmostEqual(row["pct_10d"], (120 / 110 - 1) * 100)
        with patch.object(job, "lookback_sessions", return_value=("2024-03-14", "2024-03-04", "2023-12-29")):
            row, = store.read_quotes(self.settings, "2024-03-15")
        self.assertIsNone(row["pct_10d"])

    def test_retired_codes_and_unverified_creation_boundaries(self):
        self.directory("2020-01-02", self.code, end="2021-05-04")
        self.directory("2026-01-05", self.other)
        objects = job._universe(self.settings, False)
        self.assertEqual(set(objects), {self.code, self.other})
        self.assertFalse(job._active(objects[self.code], "2019-12-31"))
        self.assertFalse(job._active(objects[self.code], "2021-05-04"))
        self.assertEqual(set(job._universe(self.settings, False, day="2020-09-01")), {self.code})
        self.assertEqual(store.published_directory(self.settings, "2019-12-31"), [])

    def test_live_quota_lag_still_reserves_other_jobs_and_protects_crash(self):
        def charged():
            return {"dataVol": 300000}
        job.budgeted_request(self.settings, self.provider, "market", 400000, charged, queued_reserve=200000)
        with self.assertRaisesRegex(ValueError, "quota_reserve"):
            job.budgeted_request(self.settings, self.provider, "market", 400000, charged, queued_reserve=200000)
        with self.assertRaisesRegex(RuntimeError, "unknown response"):
            job.budgeted_request(self.settings, self.provider, "market", 300000,
                                 lambda: (_ for _ in ()).throw(RuntimeError("unknown response")))
        with self.assertRaisesRegex(ValueError, "quota_reserve"):
            job.budgeted_request(self.settings, self.provider, "market", 201000, charged)

    def test_bad_price_rejects_one_row_and_preserves_receipt(self):
        d = "2026-11-12"
        raw = self.provider.quotes([self.code, self.other], d, d)
        raw["tables"][0]["table"]["low"] = [6]
        with patch.object(self.provider, "quotes", return_value=raw):
            result = job._accept_batch(self.settings, self.provider, [self.code, self.other], [d], 0)
        self.assertEqual(result["rows"], 1)
        checks = {r["index_code"]: r for r in store.rows_for(self.settings, "quote_checks", d)}
        self.assertEqual(checks[self.code]["rejected"], 1)
        self.assertIn("invalid_index_high_low", checks[self.code]["rejection_reasons"])
        self.assertEqual(checks[self.other]["observed"], 1)
        self.assertEqual(store.validate(self.settings)["integrity"], "verified")

    def test_extension_depends_on_modern_completeness_for_individual_code(self):
        self.directory("2020-01-02", self.code, start="2016-01-01")
        universe = {self.code: {"start_date": "2016-01-01", "end_date": None},
                    self.other: {"start_date": "2017-01-01", "end_date": None}}
        self.quote("2020-01-02", 100)
        with patch.object(job, "trading_days", return_value=["2020-01-02"]):
            selected = job._modern_eligible(self.settings, universe, "2020-01-02")
        self.assertEqual(set(selected), {self.code})
        job._accept_batch(self.settings, self.provider, [self.other], ["2020-01-02"], 0)
        with patch.object(job, "trading_days", return_value=["2020-01-02"]):
            selected = job._modern_eligible(self.settings, universe, "2020-01-02")
        self.assertEqual(set(selected), {self.code, self.other})

    def test_integrity_includes_original_response(self):
        self.quote("2024-03-01", 109)
        published, = store._refs(self.settings, "quotes")
        path = store.raw_path(self.settings, published["receipt_id"])
        Path(path).write_bytes(b"broken")
        self.assertEqual(store.validate(self.settings)["integrity"], "failed")

    def test_verified_amount_only_fills_missing_hq_and_keeps_both_receipts(self):
        from quant_core.ths_index_amounts import COLUMNS
        day = "2026-03-19"
        original = job._accept_batch(self.settings, self.provider, [self.code], [day], 0)
        receipt = store.save_raw(self.settings, "quote_amounts", {}, {"amount": 104}, day)
        row = dict(trade_date=day, index_code=self.code, amount=104, receipt_id=receipt,
                   observed_at="2026-03-19T14:00:00Z", status="verified")
        store.save_partition(self.settings, "quote_amounts", day, receipt, [row], COLUMNS)
        r, = store._quote_query(self.settings, day, day, "select * from quotes")
        self.assertEqual((r["hq_amount"], r["amount"], r["amount_source"]), (None, 104, "ths_trans_amt_index"))
        self.assertTrue(r["all_fields"])
        self.assertEqual((r["receipt_id"], r["amount_receipt_id"]), (original["receipt_id"], receipt))
        self.quote(day, 111, key="superseding")
        r, = store._quote_query(self.settings, day, day, "select * from quotes")
        self.assertEqual((r["hq_amount"], r["amount"], r["amount_source"]), (111, 111, "history_data"))
