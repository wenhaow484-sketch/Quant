"""Verify that the quality panel can attribute a missing value to a halt only with evidence."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from quant_core.auction_named_review import review_folder
from quant_core.config import load_settings
from quant_core.market_factor_store import update_pointer, write_object
from quant_core.workbench_auction_acceptance import auction_accepted_quality


class AcceptedAuctionQualityTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        warehouse = Path(self.temp.name).resolve()
        self.settings = replace(load_settings(), warehouse=warehouse, reports=warehouse / "reports")
        self.folder = review_folder(self.settings).parent
        self.folder.mkdir(parents=True)
        self.days = {"2026-11-30": {"version": "published"}}

    def store(self, record):
        return write_object(self.settings, self.settings.warehouse / "objects", record)

    def publish(self, *, have_audit=True, mismatch=False):
        span = dict(first="2026-11-30", last="2026-11-30")
        contract = {}
        if have_audit:
            contract["audit"] = self.store(dict(**span, result="complete_for_trading_sessions",
                selected_manifests={} if mismatch else self.days,
                totals=dict(rows=5, final_verified=4, confirmed_halt_and_zero_daily_turnover=1)))
        ref = self.store(dict(**span, manifests=self.days, publication_contract=self.store(contract),
                              expected=5, usable=4, statuses={"traded": 3, "no_trade": 1,
                                                              "suspended_missing_auction": 1}))
        update_pointer(self.folder / "published_latest.json", {"ref": ref})

    def test_only_reported_and_verified_halts_are_presented_as_confirmed(self):
        self.assertIsNone(auction_accepted_quality(self.settings))
        self.publish(have_audit=False)
        self.assertIsNone(auction_accepted_quality(self.settings))
        self.publish()
        summary = auction_accepted_quality(self.settings)
        self.assertEqual([summary[k] for k in ("expected", "usable", "suspended", "pending")],
                         [5, 4, 1, 0])

    def test_rejects_a_report_belonging_to_other_manifests(self):
        self.publish(mismatch=True)
        with self.assertRaisesRegex(ValueError, "不一致"):
            auction_accepted_quality(self.settings)
