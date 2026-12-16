"""Coverage, rankings and version-pinned security drill on a synthetic market release."""

from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import pandas as pd

from quant_core.lake import parquet_new
from quant_core.market_factor_store import KIND, update_pointer, write_object
from quant_core.market_factor_values import FACTORS, coverage
from quant_core.market_month import file_reference
from quant_core.workbench.market import CORE_MISSING, CORE_WAIT, MarketFactorView, release_refs


def fixture(settings):
    folder = settings.reports / KIND
    day = pd.Timestamp("2019-07-01")
    rows = []
    for n, value in enumerate([1., 1., 3., None, 9.]):
        code = f"00000{n}.SZ"
        row = dict(stock_code=code, security_id=code, trade_date=day, entry_candidate=n != 4,
                   open=2., high=3., low=1., close=1. + n, volume_shares=1000., amount_cny=2000.,
                   open_post=2., close_post=1. + n, post_chain="2019", is_suspended=False,
                   identity_warning=False, units_verified=True, trade_status_native="0")
        for factor in FACTORS:
            row.update({factor: value, factor+"_status": "valid" if value is not None else "insufficient_history"})
        rows.append(row)
    frame = pd.DataFrame(rows)
    path = settings.mart / "fixture.parquet"
    parquet_new(frame, path)
    summary, daily = coverage(frame, "2019-07")
    part = dict(period="2019-07",source_key="fixture",proofs=[],rows=5,eligible=4,calendar=["2019-07-01"],data=file_reference(settings,path),
                summary=summary, quality=write_object(settings, folder / "quality", daily))
    manifest = dict(kind=KIND, research_ready=False, periods=["2012-01", "2019-06", "2019-07"],
                    core_months=["2019-06", "2019-07"], months={"2019-07": part})
    write_object(settings, folder / "releases", {**manifest, "months": {}})
    ref = write_object(settings, folder / "releases", manifest)
    update_pointer(folder / "current.json", ref)
    return ref, manifest


class MarketFactorViewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.settings = SimpleNamespace(warehouse=root, reports=root/"reports", mart=root/"mart")
        self.ref, manifest = fixture(self.settings)
        self.view = MarketFactorView(self.settings, self.ref, manifest, {})

    def test_expected_periods_and_eligible_counts(self):
        data = self.view.timeline(self.view.months, None)
        self.assertEqual(data["totals"], [None, None, 4])
        self.assertEqual(data["rows"][0]["cells"], [
            {"pending": CORE_MISSING}, {"pending": CORE_WAIT}, {"ok": 3, "why": {"insufficient_history": 1}}])
        self.assertEqual(self.view.days("mom_5", "2019-07")[0]["ok"], 3)
        refs = release_refs(self.settings, self.ref)
        self.assertEqual(len(refs), 2)
        self.assertEqual(refs[self.ref["sha256"]], self.ref)

    def test_prefix_and_missing_filters_preserve_whole_pool_tie_ranks(self):
        def read(query="", **kwargs):
            return self.view.securities("mom_5", "2019-07", "2019-07-01", query, **kwargs)
        row = read("000001").iloc[0]
        self.assertEqual((row.mean_rank, row.rank_percentile, row.rank_denominator), (1.5, .5, 3))
        self.assertEqual(read(missing_only=True).stock_code.tolist(), ["000003.SZ"])
        self.assertTrue(pd.isna(read("000004").iloc[0].mean_rank))
        self.assertTrue(read("' or 1=1 --").empty)

    def test_mismatched_daily_totals_fail_closed(self):
        self.view.parts["2019-07"]["eligible"] += 1
        with self.assertRaises(ValueError):
            self.view.days("mom_5", "2019-07")

    def test_latest_core_annotation_does_not_add_factor_observations(self):
        folder = self.settings.reports / "evidence"
        plan = write_object(self.settings, folder, {"fingerprint": "fixture"})
        progress = write_object(self.settings, folder, {"plan_fingerprint": "fixture", "months": {"2012-01": {}}})
        receipt = write_object(self.settings, folder, {"kind": "early_history_live_v1", "plan": plan,
                                                       "refs": {"progress": progress}})
        pointer = self.settings.reports / "early_history_live_v1" / "fixture" / "current.json"
        pointer.parent.mkdir(parents=True)
        update_pointer(pointer, receipt)
        self.view.manifest["sources"] = {"early_plan": plan}
        self.assertEqual(self.view.update_pending_cores(), progress)
        self.assertEqual(self.view.cell("mom_5", "2012-01"), {"pending": CORE_WAIT})
        self.assertNotIn("2012-01", self.view.parts)


if __name__ == "__main__":
    unittest.main()
