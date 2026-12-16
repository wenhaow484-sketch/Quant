"""Synthetic only. Locked observation ranks and retrospective evidence are never orders."""

import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import pandas as pd

from quant_core import premarket_observations as obs
from quant_core import premarket_observations_archive as archive
from quant_core.premarket_clock import cutoff


class ArchiveTests(TestCase):
    def test_two_seals_strict_beijing_cutoff_and_chronology(self):
        d, t = "2026-12-11", "2026-12-14"
        parent = dict(sealed_at=d + "T15:30:00+08:00")
        item = dict(next_session=t, sealed_at=t + "T01:14:59+00:00")
        now = cutoff(t)
        self.assertTrue(archive.seal(d, item, parent, now)["timely"])
        item["sealed_at"] = t + "T01:15:00+00:00"
        self.assertFalse(archive.seal(d, item, parent, now)["timely"])
        for stamp in [d + "T15:29:00+08:00", t + "T09:16:00+08:00", t + "T09:14:59"]:
            with self.assertRaises(ValueError):
                archive.seal(d, item | dict(sealed_at=stamp), parent, now)

    def test_calendar_uses_twenty_consecutive_sessions_and_actual_next_session(self):
        dates = pd.bdate_range("2026-11-16", periods=22).strftime("%Y-%m-%d").tolist()
        signal = dict(next_session=dates[20], sources=dict(window=dates[:20]))
        archive.check_window(dates, dates[19], signal)
        for bad in [signal | dict(next_session=dates[21]), signal | dict(sources=dict(window=dates[1:21]))]:
            with self.assertRaisesRegex(ValueError, "session_window"):
                archive.check_window(dates, dates[19], bad)
        with self.assertRaisesRegex(ValueError, "calendar"):
            archive.check_window(dates[::-1], dates[19], signal)

    def test_all_ranks_unranked_tail_and_top_are_compared(self):
        frame = pd.DataFrame(
            [
                dict(
                    security_id=f"id{i}",
                    stock_code=f"symbol{i}",
                    score=20 - i,
                    status="ok",
                    rank=i,
                    mean_amount_cny=100 + i,
                )
                for i in range(1, 13)
            ]
        )
        frame.loc[11, ["score", "rank", "mean_amount_cny"]] = float("nan")
        sig = dict(rows=12, ranked=11, top=frame.iloc[:10][archive.TOP_FIELDS].to_dict("records"))
        archive.validate_ranks(sig, frame.copy(), frame)
        for field, value in [("status", "other"), ("stock_code", "symbol1"), ("rank", 5)]:
            bad = frame.copy()
            bad.loc[11, field] = value
            with self.assertRaises(ValueError):
                archive.validate_ranks(sig, bad, frame)
        with self.assertRaisesRegex(ValueError, "top"):
            archive.validate_ranks(sig | dict(top=sig["top"][::-1]), frame, frame)

    def test_economic_revision_cannot_be_silently_rebased(self):
        inputs = Mock()
        original = pd.DataFrame([{k: 1 for k in archive.FIELDS}])
        inputs.quotes.side_effect = [
            original,
            original.assign(finance=2),
            original,
            original.assign(amount_cny=2),
        ]
        self.assertTrue(obs._compare(inputs, "d", "a", "b"))
        with self.assertRaisesRegex(ValueError, "material_revision"):
            obs._compare(inputs, "d", "a", "b")

    def test_wrong_date_duplicate_or_empty_partition_rejected(self):
        day = "2026-12-11"
        frame = pd.DataFrame([dict(stock_code="sym", trade_date=pd.Timestamp(day))])
        for bad in [
            frame[:0],
            pd.concat([frame, frame]),
            frame.assign(trade_date=pd.Timestamp("2026-12-10")),
        ]:
            with self.assertRaisesRegex(ValueError, "day_rows"):
                archive._one_day(bad, day)


class QuoteTests(TestCase):
    def setUp(self):
        self.day = "2026-12-14"
        self.slot = dict(security_id="id", stock_code="symbol", rank=1, previous_close="10.00")
        stamp = self.day + "T16:00:00+08:00"
        self.bar = dict(
            open=10,
            pre_close=10,
            limit_up=11,
            limit_down=9,
            trade_status_native="0",
            is_st=False,
            is_suspended=False,
            identity_warning=False,
            in_trade_list=True,
            units_verified=True,
            **dict.fromkeys(archive.TIMES, stamp),
        )
        self.auction = dict(
            security_id="id",
            auction_price=10,
            auction_volume_shares=10000,
            auction_amount_cny=100000,
            amount_basis="provider_reported",
            price_basis="daily_open_checked_with_ifind",
            status="traded",
            source="iFinD",
            received_at=stamp,
        )

    def evaluate(self, *, price=10, shares=10000, changes=None, bar=None, receipt=True):
        auction = self.auction | dict(
            auction_price=price, auction_volume_shares=shares, auction_amount_cny=price * shares
        )
        return obs.evidence(
            self.slot, self.day, self.bar | dict(open=price) | (bar or {}), auction | (changes or {}), receipt
        )

    def test_quote_conditions_are_not_premarket_approval(self):
        ok = self.evaluate()
        self.assertEqual(ok["comparison_line"], "10.10")
        self.assertTrue(ok["quote_conditions_only"] and ok["independent_amount"])
        self.assertFalse(ok["timely_status_timestamps"] or ok["preopen_verified"] or ok["admitted"])
        early = self.evaluate(bar=dict.fromkeys(archive.STATUS_TIMES, self.day + "T09:14:00+08:00"))
        self.assertTrue(early["timely_status_timestamps"])
        self.assertFalse(early["preopen_verified"])

    def test_strict_line_impact_and_size_edge_are_independent(self):
        self.assertFalse(self.evaluate(price=10.10)["checks"]["strict_cross"])
        near = self.evaluate(price=10.09)
        self.assertTrue(near["checks"]["strict_cross"])
        self.assertFalse(near["checks"]["impact_within_line"])
        self.assertFalse(self.evaluate(shares=9999)["checks"]["one_lot_capacity"])
        self.assertTrue(self.evaluate(price=10.08, shares=10000)["quote_conditions_only"])
        self.slot["previous_close"] = "10.99"
        self.assertEqual(self.evaluate()["comparison_line"], "11.09")

    def test_missing_flags_stale_reference_or_suspension_fail_closed(self):
        for field, bad in dict(
            limit_down=None,
            limit_up=None,
            trade_status_native=None,
            is_suspended=True,
            is_st=True,
            in_trade_list=None,
            identity_warning=True,
            units_verified=False,
            st_observed_at=None,
            plain_received_at=None,
            pre_close=9.95,
            open=9.99,
        ).items():
            with self.subTest(field=field):
                self.assertFalse(self.evaluate(bar={field: bad})["quote_conditions_only"])

    def test_missing_receipt_zero_invalid_volume_and_no_trade_never_infer_auction(self):
        for field, bad in dict(
            auction_volume_shares=10000.5,
            auction_amount_cny=99000,
            status="no_trade",
            auction_price=float("nan"),
            security_id="renamed",
            received_at=self.day + "T09:15:00+08:00",
        ).items():
            self.assertFalse(self.evaluate(changes={field: bad})["quote_conditions_only"])
        self.assertFalse(self.evaluate(receipt=False)["quote_conditions_only"])
        self.assertFalse(self.evaluate(shares=0)["quote_conditions_only"])
        missing = obs.evidence(self.slot, self.day, {}, {}, False)
        self.assertFalse(missing["checks"]["verified_volume"] or missing["checks"]["strict_cross"])

    def test_computed_amount_is_never_independent_corroboration(self):
        result = self.evaluate(
            changes=dict(
                price_basis="auction_shares_times_unadjusted_open",
                amount_basis="shares_times_unadjusted_open",
            )
        )
        self.assertTrue(result["quote_conditions_only"])
        self.assertFalse(result["independent_amount"])

    def test_pending_and_late_days_retain_slots_without_evaluation(self):
        opening = cutoff(self.day) + timedelta(minutes=10)
        row = dict(timely=True, target=self.day)
        self.assertEqual(obs.phase(row, opening - timedelta(seconds=1)), "pending")
        self.assertEqual(obs.phase(row, opening), "elapsed")
        self.assertEqual(obs.phase(row | dict(timely=False), opening), "late")
        rows = [dict(phase=p, top=[dict(group="primary")]) for p in ["pending", "late"]]
        self.assertEqual(obs._counts(rows, "primary")["slots"], 0)

    def test_reserves_are_never_substituted_and_missing_day_stays_in_denominator(self):
        row: dict = dict(phase="elapsed", target=self.day, top=[self.slot | dict(group="primary")])
        obs._read_day(Mock(), row, dict(days={}), None)
        row["top"].append(dict(group="reserve", evidence=self.evaluate()))
        picked = obs._counts([row], "primary")
        self.assertEqual((picked["slots"], picked["conditions"]), (1, 0))
        self.assertEqual(obs._counts([row], "reserve")["conditions"], 1)
        self.assertEqual(row["top"][0]["rank"], 1)


class PublicationTests(TestCase):
    def test_audit_reads_only_elapsed_targets_and_rejects_concurrent_change(self):
        fake = Mock()
        fake.cohort.return_value = [
            dict(
                day=d,
                target=t,
                original_quotes="same",
                rows=11,
                ranked=10,
                timely=timely,
                top=[
                    dict(rank=r, stock_code=str(r), security_id=str(r), previous_close="10")
                    for r in range(1, 11)
                ],
            )
            for d, t, timely in [
                ("2026-01-01", "2026-01-02", True),
                ("2026-01-03", "2026-01-04", False),
                ("2026-01-05", "2026-01-06", True),
            ]
        ]
        close = dict(release="first", days={r["day"]: dict(data="same") for r in fake.cohort.return_value})
        with (
            patch.object(obs, "datetime") as clock,
            patch.object(archive, "OriginalInputs", return_value=fake),
            patch.object(obs.closing_update, "latest", return_value=close) as latest,
            patch.object(obs.opening_auction, "releases", return_value={}) as catalog,
        ):
            clock.now.return_value = cutoff("2026-01-06")
            result = obs.audit("settings")
            self.assertEqual(result["summary"]["phases"], dict(elapsed=1, late=1, pending=1))
            self.assertEqual(result["summary"]["groups"]["primary"]["slots"], 5)
            self.assertTrue(
                all(c.args == ("settings", "2026-01-02", "2026-01-02") for c in catalog.call_args_list)
            )
            for row in result["days"][1:]:
                self.assertTrue(all("evidence" not in s for s in row["top"]))
            latest.side_effect = [close, close | dict(release="changed")]
            with self.assertRaisesRegex(ValueError, "inputs_changed"):
                obs.audit("settings")

    def test_read_only_default_no_mutable_pointer_and_collision_guard(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = SimpleNamespace(warehouse=root, state=root / "state", reports=root / "reports")
            report = dict(summary=dict(admitted=False), days=[dict(top=[])])
            with patch.object(obs, "audit", return_value=report):
                self.assertFalse(obs.run(settings)["written"])
                self.assertEqual(list(root.iterdir()), [])
                with self.assertRaisesRegex(ValueError, "write_flag"):
                    obs.run(settings, write="false")
                result = obs.run(settings, write=True)
                self.assertEqual(obs.run(settings, write=True), result)
                target = root / result["release"]["path"]
                self.assertEqual(json.loads(target.read_bytes()), report)
                self.assertEqual(list(root.rglob("*.json")), [target])
                target.write_text("{}", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "immutable"):
                    obs.run(settings, write=True)
                self.assertEqual(target.read_bytes(), b"{}")
