"""合成跨月报价、冻结证据与独立版本读回。"""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from quant_core import mature_label_bridge as bridge
from quant_core import mature_label_bridge_evidence as evidence
from quant_core.infra.publication import PublicationReader


class MatureLabelTests(unittest.TestCase):
    def setUp(self):
        self.days = pd.bdate_range("2026-10-22", periods=28)
        self.code = "000001.SZ"
        amount = np.arange(len(self.days), dtype=float) + 11.0
        self.daily = pd.DataFrame(
            dict(
                stock_code=self.code,
                security_id="issuer",
                trade_date=self.days,
                identity_warning=False,
                entry_candidate=True,
                is_st=False,
                is_suspended=False,
                trade_status_native="0",
                units_verified=True,
                volume_shares=1000.0,
                open=amount,
                close=amount + 1.0,
                open_post=2 * amount,
                close_post=2 * (amount + 1.0),
            )
        )
        self.old = self.daily.iloc[:7][
            bridge.KEYS + ["entry_candidate", "identity_warning", "is_st", "is_suspended"]
        ].copy()
        self.old["return_policy"] = bridge.IDENTITY_POLICY
        self.old["label_open_post_entry_date"] = self.days[1:8]
        for h in bridge.HORIZONS:
            exits = self.days[h + 1 : h + 8]
            self.old[f"label_open_post_exit_date_{h}"] = exits
            self.old[f"label_open_post_available_at_{h}"] = exits.tz_localize(evidence.ZONE) + pd.Timedelta(
                hours=15, minutes=1
            )
            self.old[f"label_open_post_{h}"] = np.nan
            self.old[f"label_open_post_valid_{h}"] = False
            self.old[f"label_open_post_status_{h}"] = bridge.MISSING
        self.old.loc[0, "label_open_post_5"] = 0.123456789
        self.old.loc[0, "label_open_post_status_5"] = bridge.OK
        self.old.loc[0, "label_open_post_valid_5"] = True
        self.old.loc[0, "label_open_post_status_10"] = "unknown_window_status"
        self.quotes = self.daily[["stock_code", "trade_date", "open_post", "close_post"]].rename(
            columns={"open_post": "open", "close_post": "close"}
        )
        self.meta = dict(
            batch_id="one",
            first="2026-10-22",
            last="2026-11-30",
            columns=["open", "close"],
            received_at="2026-11-30T15:20:00+00:00",
        )
        self.through = str(self.days[-1].date())

    def evaluate(self, windows=None, retired=None, through=None):
        return bridge._evaluate(
            self.old,
            self.daily,
            self.days,
            through or self.through,
            retired or {},
            [(self.quotes, self.meta)] if windows is None else windows,
        )

    def test_new_prices_preserve_frozen_values_and_have_no_feature_columns(self):
        before = self.old.copy()
        frame, report, sources = self.evaluate()
        pd.testing.assert_frame_equal(before, self.old)
        self.assertEqual(len(frame), len(before))
        self.assertEqual(frame.label_open_post_5.iloc[0], 0.123456789)
        self.assertEqual(frame.label_open_post_status_10.iloc[0], "unknown_window_status")
        self.assertTrue(pd.isna(frame.label_open_post_10.iloc[0]))
        self.assertAlmostEqual(
            frame.label_open_post_20.iloc[0], self.daily.open_post.iloc[21] / self.daily.open_post.iloc[1] - 1
        )
        self.assertEqual(frame.witness_batch_20.iloc[0], "one")
        self.assertEqual(frame.witness_received_at_20.iloc[0], pd.Timestamp(self.meta["received_at"]))
        self.assertTrue(frame.evaluation_only.all())
        self.assertFalse(frame.research_ready.any() or frame.executable_label_verified.any())
        self.assertFalse(set(frame.columns) & {"entry_candidate", "is_st", "open", "close", "features_valid"})
        self.assertEqual(report["horizons"]["5"]["added"], 6)
        self.assertEqual(report["all_horizon_observations"]["rows"], 21)
        json.dumps([report, sources], allow_nan=False)

    def test_no_stitch_of_short_windows_or_missing_middle(self):
        sets = [
            [(self.quotes.iloc[:16], self.meta), (self.quotes.iloc[15:], self.meta | {"batch_id": "two"})],
            [(self.quotes.drop(index=12), self.meta)],
            [],
        ]
        for windows in sets:
            frame, _, _ = self.evaluate(windows=windows)
            self.assertTrue(frame.label_open_post_20.isna().all())
            self.assertTrue(frame.label_open_post_status_20.eq("unverified_open_post_bridge").all())
            self.assertTrue(frame.witness_batch_20.isna().all())

    def test_bad_second_window_cannot_be_ignored(self):
        wrong = self.quotes.copy()
        wrong.loc[11, "close"] *= 1.01
        result, summary, _ = self.evaluate(
            windows=[(self.quotes, self.meta), (wrong, self.meta | {"batch_id": "bad"})]
        )
        self.assertEqual(summary["evidence"]["conflict_keys"], 1)
        self.assertTrue(result.label_open_post_status_20.eq("adjustment_conflict").all())
        self.assertTrue(result.label_open_post_20.isna().all())
        self.assertTrue(result.label_open_post_valid_5.iloc[1])

    def test_entry_exit_and_intermediate_status_keep_original_dates(self):
        self.old.loc[1, ["is_suspended", "entry_candidate"]] = [True, False]
        self.daily.loc[1, "entry_candidate"] = False
        self.daily.loc[1, ["is_suspended", "trade_status_native"]] = [True, "1"]
        self.daily.loc[22, ["is_suspended", "trade_status_native"]] = [True, "1"]
        self.daily.loc[23, "volume_shares"] = 0
        frame, _, _ = self.evaluate()
        self.assertEqual(frame.label_open_post_status_20.iloc[0], "entry_suspended")
        self.assertEqual(frame.label_open_post_status_20.iloc[1], "planned_exit_suspended")
        self.assertEqual(frame.label_open_post_status_20.iloc[2], "unverified_endpoint_volume")
        self.assertTrue(frame.label_open_post_valid_20.iloc[3])
        self.assertEqual(frame.label_open_post_exit_date_20.iloc[0], self.days[21])

    def test_missing_membership_changed_identity_and_known_retirement_fail_closed(self):
        for key, value, status in (
            ("security_id", "other", "historical_identity_conflict"),
            ("identity_warning", True, "historical_identity_conflict"),
            ("trade_status_native", None, "unknown_window_status"),
        ):
            saved = self.daily.loc[13, key]
            self.daily.loc[13, key] = value
            frame, _, _ = self.evaluate()
            self.assertTrue(frame.label_open_post_status_20.eq(status).all())
            self.daily.loc[13, key] = saved
        frame, _, _ = self.evaluate(retired={self.code: self.days[17]})
        self.assertTrue(frame.label_open_post_status_20.eq("delisted_by_planned_exit").all())
        self.daily = self.daily.drop(index=10)
        frame, _, _ = self.evaluate()
        self.assertTrue(frame.label_open_post_status_20.eq("historical_membership_gap").all())

    def test_unmatured_not_filled_and_original_clocks_rechecked(self):
        frame, _, _ = self.evaluate(through=str(self.days[19].date()))
        self.assertTrue(frame.label_open_post_status_20.eq(bridge.AWAITING).all())
        self.old.loc[2, "label_open_post_available_at_10"] -= pd.Timedelta(minutes=1)
        with self.assertRaises(ValueError):
            self.evaluate()

    def test_duplicate_keys_or_changed_original_population_cannot_pass(self):
        with self.assertRaises(ValueError):
            self.evaluate(windows=[(pd.concat([self.quotes, self.quotes]), self.meta)])
        self.old.loc[0, "entry_candidate"] = False
        with self.assertRaises(ValueError):
            self.evaluate()

    def test_witness_is_not_a_core_input_and_cannot_arrive_after_cutoff(self):
        records = [
            dict(batch_id="excluded", fetched_at="2026-11-25T10:00:00Z"),
            dict(batch_id="after", fetched_at="2026-12-01T00:00:00Z"),
        ]
        with patch.object(evidence, "_records", return_value=records):
            got = list(
                evidence.local_windows(
                    None,
                    None,
                    boundary=self.days[7],
                    last_exit=self.days[-1],
                    through="2026-11-30",
                    excluded={"excluded"},
                    minimum_horizon=5,
                )
            )
        self.assertEqual(got, [])

    def test_no_write_by_default_and_isolated_immutable_publication(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            settings = SimpleNamespace(warehouse=root, state=root / "state", mart=root / "mart")
            snapshot = {"sha256": "synthetic"}
            data, summary, refs = self.evaluate()
            report = summary | dict(
                kind=bridge.KIND,
                version="a" * 64,
                inputs=dict(snapshot=snapshot, original={"data": {"sha256": "old"}}, witnesses=refs),
            )
            with (
                patch.object(bridge, "mature_label_bridge", return_value=(data, report)),
                patch.object(bridge.data_api, "freeze_snapshot", return_value=snapshot) as capture,
            ):
                run = lambda **kw: bridge.run_mature_label_bridge(settings, through=self.through, **kw)
                self.assertIsNone(run()["release"])
                self.assertFalse(any(root.iterdir()))
                release = run(write=True)["release"]
                self.assertEqual(release, run(write=True)["release"])
                saved = PublicationReader(settings).json(release)
                self.assertTrue(saved["evaluation_only"])
                self.assertFalse(saved["research_ready"])
                self.assertFalse(list(root.rglob("current.json")))
                capture.return_value = {"sha256": "changed"}
                with self.assertRaises(ValueError):
                    run(write=True)
                capture.return_value = snapshot
                (root / saved["data"]["path"]).write_bytes(b"corrupt")
                with self.assertRaises(ValueError):
                    run(write=True)
                self.assertEqual((root / saved["data"]["path"]).read_bytes(), b"corrupt")


if __name__ == "__main__":
    unittest.main()
