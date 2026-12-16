from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import pandas as pd

from quant_core import quality_reviews as q


class IsolatedReviews(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.s = SimpleNamespace(warehouse=root, data_root=root.parent, reports=root/"reports")
        self.day = "2026-12-15"

    def test_repeated_valuation_readback_keeps_nulls_previous_and_no_research_admission(self):
        frame = pd.DataFrame(dict(trade_date=pd.to_datetime([self.day]*2), stock_code=["A","B"],
                                  security_id=[1,2], size=[4.,None],
                                  observed_at=pd.to_datetime(["2026-12-15T23:00:00+08:00",None])))
        doc = dict(snapshot_sha256="anchor", research_ready=False, prospective=False,
                   unavailable_features=["cashflow"], total=dict(rows=2, sessions=1,
                   historical_replay={"joint": {"present": 1}}, joint_with_timely_receipts=1))
        self.assertIsNone(q.status(self.s, "valuation"))
        self.assertFalse(self.s.reports.exists())
        with (patch.object(q.financial_bridge, "financial_bridge", return_value=(frame, doc)),
              patch.object(q.data_api, "freeze_snapshot", return_value=dict(sha256="anchor")) as snapshot):
            a = q.publish(self.s, "valuation", self.day)
            self.assertEqual(a, q.publish(self.s, "valuation", self.day))
            self.assertFalse(a["research_ready"] or a["preopen_eligible"])
            self.assertEqual(a["summary"]["present"], 1)
            b = q.publish(self.s, "valuation", "2026-12-16")
            self.assertNotEqual(a["version"], b["version"])
            self.assertEqual(q._current(self.s, "valuation")["previous"], a["manifest"])
            with self.assertRaisesRegex(ValueError, "cutoff_regression"):
                q.publish(self.s, "valuation", self.day)
            snapshot.side_effect = [dict(sha256="anchor"), dict(sha256="changed")]
            with self.assertRaisesRegex(ValueError, "snapshot_changed"):
                q.publish(self.s, "valuation", "2026-12-17")
            self.assertEqual(q.status(self.s, "valuation"), b)

    def test_refuses_replacing_or_widening_a_review(self):
        frame = pd.DataFrame(dict(k=[1,2], v=[None,0.]))
        path = self.s.warehouse / "partial.parquet"
        q._verified_copy(self.s, frame, path)
        with self.assertRaisesRegex(ValueError, "readback"):
            q._verified_copy(self.s, frame.fillna(0), path)
        with self.assertRaisesRegex(ValueError, "unknown_review_domain"):
            q.status(self.s, "..")

    def test_lhb_keeps_orphans_and_crosschecks_versions(self):
        doc = dict(preopen_eligible=False, first="2020-01-02", last=self.day, manifest_set_sha256=q.fingerprint({}),
                   counts=dict(events=7, unresolved_events=2, available_at=0), sessions=1,
                   unlinked_rows=[{"rank":1}], missing=[])
        with (patch.object(q.lhb_history_review, "review", return_value=doc),
              patch.object(q.lhb_history_review, "manifest_refs", return_value={}) as manifests):
            saved = q.publish(self.s, "lhb", self.day)
            self.assertEqual(saved["summary"]["unlinked"], 1)
            self.assertFalse(saved["preopen_eligible"])
            manifests.return_value = {"2020-01":"changed"}
            with self.assertRaisesRegex(ValueError,"lhb_reviews_changed"):
                q.publish(self.s, "lhb", self.day)
            self.assertEqual(q.status(self.s, "lhb"), saved)
