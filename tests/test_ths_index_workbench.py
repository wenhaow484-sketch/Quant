from datetime import datetime
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from quant_core import data_api
from quant_core import ths_index_continuity as alternate
from quant_core import ths_index_job as job
from quant_core import ths_index_members as members
from quant_core import ths_index_store as store
from quant_core.config import Settings

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ths_after_close as closing


class IndexWorkbenchTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.s = Settings(root / "config", root, root, root/"raw", root/"core", root/"mart",
                          root/"state", root/"reports", root/"catalog", "")

    def test_same_index_once_missing_values_and_separate_scopes(self):
        entry = dict(trade_date="2024-02-01", name="测试", index_code="886058.TI", group="concept",
                     start_date=None, end_date=None, scope="dated_directory", directory_receipt_id="dir")
        directory = [entry, entry | {"group": "combined", "scope": "screen"},
                     entry | {"index_code": "881271.TI", "group": "industry"},
                     entry | {"index_code": "885499.TI", "end_date": "2024-02-02"}]
        with (patch.object(store, "published_directory", return_value=directory),
              patch.object(store, "read_quotes", return_value=[{"index_code": "886058.TI", "pct_change": 6.56,
                                                                 "receipt_id": "prices"}]),
              patch.object(members, "read_breadth", return_value=[{"index_code": "886058.TI", "up_count": 17,
                                                                  "scope": "official_count", "receipt_id": "breadth"}])):
            rows = data_api.read_ths_index_ranking(self.s, "2024-02-02", "combined")
            self.assertEqual([r["index_code"] for r in rows], ["886058.TI", "881271.TI"])
            self.assertEqual(rows[0]["directory_date"], "2024-02-01")
            self.assertEqual((rows[0]["directory_scope"], rows[0]["breadth_scope"]), ("screen", "official_count"))
            self.assertEqual([rows[0][k] for k in ("directory_receipt_id", "quote_receipt_id", "breadth_receipt_id")],
                             ["dir", "prices", "breadth"])
            self.assertIsNone(rows[1]["quote_receipt_id"])
            self.assertIsNone(rows[1].get("pct_change"))
            self.assertEqual(len(data_api.read_ths_index_ranking(self.s, "2024-02-02", "concept")), 1)

    def test_alt_date_must_be_same_closed_session_and_requires_independent_credentials(self):
        now = datetime(2026, 12, 2, 20, 32, tzinfo=job.CHINA)
        with patch.dict("os.environ", {"HITHINK_FINANCE_API_KEY": ""}):
            self.assertEqual(alternate.compare_today(self.s, "2026-12-01", now=now)["status"], "current_snapshot_only")
            self.assertEqual(alternate.compare_today(self.s, "2026-12-02", now=now)["status"],
                             "waiting_for_alternate_credentials")
        snap = {"data": {"timestamp": int(now.replace(hour=14).timestamp()*1000), "item": [{"thscode": "886058.TI"}]}}
        with self.assertRaisesRegex(ValueError, "outside_requested_session"):
            alternate._items(snap, "2026-12-02", closing=True)
        self.assertEqual(alternate.continuity_status(self.s)["matched_days"], 0)

    def test_one_failed_domain_leaves_an_explicit_gap_and_other_domains_run(self):
        day = "2026-12-02"
        now = datetime(2026, 12, 2, 20, 30, tzinfo=job.CHINA)
        coverage = dict(expected=16, observed=16, all_16_registered=True)
        with (patch.object(job, "trading_days", return_value=[day]), patch.object(store, "has_partition", return_value=True),
              patch.object(store, "published_directory", return_value=[dict(index_code="886058.TI", group="concept",
                                                                             start_date=day, end_date=None)]),
              patch.object(job, "sync", side_effect=ValueError("quota_reserve:market")) as prices,
              patch.object(members, "run_members", return_value={}) as lists,
              patch.object(members, "run_breadth", return_value={}),
              patch.object(store, "read_quotes", return_value=[]),
              patch.object(members, "read_breadth", return_value=[{"index_code":"886058.TI","status":"verified"}]),
              patch.object(members, "coverage_status", return_value={"index_members":coverage,"block_members":coverage}),
              patch.object(alternate, "compare_today", return_value={"status": "waiting_for_alternate_credentials"})):
            result = closing.run(self.s, object(), day, now)
            self.assertEqual(result["status"], "daily_gaps")
            self.assertEqual(result["missing_quotes"], ["886058.TI"])
            self.assertEqual(result["stages"]["quotes"]["status"], "quota_reserve")
            self.assertEqual(lists.call_count, 2)
            self.assertEqual(prices.call_count, 1)
