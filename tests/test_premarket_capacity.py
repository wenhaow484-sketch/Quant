"""Synthetic Q-049 records only. No market catalog, trading interface or private settings."""

import contextlib
import io
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import pandas as pd

from quant_core import premarket_capacity as capacity
from quant_core import premarket_capacity_sources as source
from quant_core import premarket_observations as obs
from quant_core import premarket_ranks as rank
from quant_core.infra.hashing import fingerprint
from scripts import premarket_capacity as cli

PROTOCOL = capacity._protocol()
TARGET = "2026-12-14"
STAMP = TARGET + "T17:00:00+08:00"


def evidence(price="10.00", volume=20000, bar=None, raw=None, receipt=True):
    daily = dict(
        open=price,
        pre_close="10",
        limit_up=11,
        limit_down=9,
        trade_status_native="0",
        is_st=False,
        is_suspended=False,
        identity_warning=False,
        in_trade_list=True,
        units_verified=True,
        **dict.fromkeys(obs.archive.TIMES, STAMP),
    )
    auction = dict(
        security_id="identity",
        auction_price=price,
        auction_volume_shares=volume,
        auction_amount_cny=str(Decimal(price) * volume),
        source="iFinD",
        status="traded",
        price_basis="daily_open_checked_with_ifind",
        amount_basis="provider_reported",
        received_at=STAMP,
    )
    candidate = dict(previous_close=10, security_id="identity")
    return obs.evidence(candidate, TARGET, daily | (bar or {}), auction | (raw or {}), receipt) | dict(
        by_panel_seal=True, same_session_receipt=True
    )


def scenario(e, name="base"):
    return capacity.scenario(e, PROTOCOL["shares"], **PROTOCOL["scenarios"][name])


class HistoricalTests(TestCase):
    def test_whole_lot_and_stressed_participation(self):
        for volume, normal, stress in ((9999, 0, 0), (10000, 1, 0), (19999, 1, 0), (20000, 2, 1)):
            for case, lots in (("base", normal), ("stress", stress)):
                result = scenario(evidence(volume=volume), case)
                self.assertEqual(result["capacity_lots"], lots)
                self.assertEqual(result["quote_conditions_only"], lots > 0)
                self.assertFalse(result["admitted"])

    def test_min_limit_strict_penetration_and_slippage(self):
        self.assertFalse(scenario(evidence("10.10"))["checks"]["strict_cross"])
        capped = scenario(evidence("10.05", bar=dict(limit_up="10.05")))
        self.assertTrue(capped["prior_line_only_cross"])
        self.assertEqual(capped["comparison_limit"], "10.05")
        self.assertFalse(capped["checks"]["strict_cross"])
        self.assertFalse(capped["checks"]["valid_band_price"])
        price = evidence("10.08")
        self.assertTrue(scenario(price)["quote_conditions_only"])
        self.assertFalse(scenario(price, "stress")["quote_conditions_only"])
        self.assertEqual(scenario(price, "stress")["slippage_cny"], "2.02")

    def test_missing_limits_preserve_only_separate_checks(self):
        for field in ["limit_up", "limit_down", "plain_received_at"]:
            result = scenario(evidence(bar={field: None}))
            self.assertTrue(result["prior_line_only_cross"])
            self.assertTrue(result["checks"]["one_lot_capacity"])
            self.assertIsNone(result["comparison_limit"])
            self.assertIn("explicit_limits", result["missing_or_failed"])
            self.assertFalse(result["quote_conditions_only"])

    def test_inactive_st_changed_reference_untrusted_or_late_receipt(self):
        bad = [
            evidence(bar={k: v})
            for k, v in dict(
                is_st=True, is_suspended=True, pre_close="9.99", units_verified=None, trade_status_native=None
            ).items()
        ]
        bad.extend(
            [
                evidence(receipt=False),
                evidence() | dict(by_panel_seal=False),
                evidence(raw=dict(status="no_trade")),
                evidence(raw=dict(auction_amount_cny=1)),
                evidence(raw=dict(security_id="other")),
                evidence(volume=0),
            ]
        )
        for item in bad:
            self.assertFalse(scenario(item)["quote_conditions_only"])
        self.assertIsNone(scenario(evidence(receipt=False))["capacity_lots"])

    def test_derived_amount_not_independent_or_preopen(self):
        item = evidence(
            raw=dict(
                amount_basis="shares_times_unadjusted_open",
                price_basis="auction_shares_times_unadjusted_open",
            )
        )
        self.assertTrue(scenario(item)["quote_conditions_only"])
        self.assertFalse(scenario(item)["with_reported_amount"])
        self.assertFalse(item["timely_status_timestamps"] or item["preopen_verified"])


class PanelTests(TestCase):
    def setUp(self):
        self.window = pd.bdate_range("2026-11-27", periods=11).strftime("%Y-%m-%d").tolist()
        self.frames = {}
        for date in self.window:
            raw = pd.DataFrame(
                dict(
                    stock_code=[f"60000{n}.SH" for n in range(1, 8)],
                    trade_date=pd.Timestamp(date),
                    close=10,
                    pre_close=10,
                    in_trade_list=True,
                    entry_candidate=True,
                    is_suspended=False,
                    is_st=False,
                    identity_warning=False,
                    units_verified=True,
                    amount_cny=rank.LIQUIDITY,
                    **dict.fromkeys(rank.TIMES, date + "T17:00:00+08:00"),
                )
            )
            raw.loc[6, "is_st"] = True
            if date == self.window[0]:
                raw.loc[0, "plain_received_at"] = TARGET + "T01:15:00+00:00"
                raw.loc[1, "plain_received_at"] = TARGET + "T01:14:59+00:00"
            self.frames[date] = rank.prepare(date, raw)
        self.data = rank.rank_window(self.window, self.frames, TARGET, source.clock.cutoff(TARGET))
        self.gate = dict(window_release=True, window_audit=True, registration=True, panel_seal=True)
        self.slots = source.slots(self.data, self.frames[self.window[-1]], self.gate)

    def test_entire_window_including_first_day_and_exclusive_cutoff(self):
        self.assertEqual(len(self.slots), 24)
        self.assertFalse(self.slots[0]["timely"])
        self.assertTrue(self.slots[1]["timely"])
        for missing in self.gate:
            late = source.slots(self.data, self.frames[self.window[-1]], self.gate | {missing: False})
            self.assertFalse(any(s["timely"] for s in late))

    def test_replay_all_scores_and_unranked_tail(self):
        source.validate_panel(self.data.copy(), self.data)
        for field, value in [
            ("stock_code", "wrong"),
            ("reason", "wrong"),
            ("eligible", True),
            ("momentum_rank", 1),
            ("clock_complete_and_timely", False),
        ]:
            bad = self.data.copy()
            bad.loc[6, field] = value
            with self.assertRaisesRegex(ValueError, "panel_"):
                source.validate_panel(bad, self.data)
        with self.assertRaisesRegex(ValueError, "rank_sequence"):
            source.slots(self.data.iloc[1:], self.frames[self.window[-1]], self.gate)

    def test_failing_primary_not_swapped_with_reserve_and_pending_retained(self):
        elapsed = dict(phase="elapsed", top=self.slots)
        pending = dict(phase="pending", top=deepcopy(self.slots))
        for slot in elapsed["top"]:
            slot["evidence"] = evidence(volume=1 if slot["rank"] == 1 else 20000)
        for row in (elapsed, pending):
            capacity._evaluate(row, PROTOCOL)
        for name in rank.METHODS:
            for group, result in [("primary", 2), ("reserve", 3)]:
                totals = capacity._group([elapsed, pending], PROTOCOL, name, group)
                self.assertEqual((totals["slots"], totals["elapsed"], totals["pending"]), (6, 3, 3))
                self.assertEqual(totals["base"]["quote_conditions_only"], result)
                self.assertEqual(totals["admitted"], 0)
        self.assertEqual(self.slots[0]["rank"], 1)
        self.assertEqual(self.slots[3]["group"], "reserve")
        self.assertIn("no_verified_actions", self.slots[0]["blockers"])
        self.assertIn("no_dated_fees", self.slots[0]["blockers"])
        self.assertIn("opening_pending_at_freeze", pending["top"][0]["blockers"])
        pending["top"][0]["evidence"] = evidence()
        with self.assertRaisesRegex(ValueError, "future_quote"):
            capacity._evaluate(pending, PROTOCOL)

    def test_pending_never_opens_partition_and_wrong_hash_rejected(self):
        pending = [dict(target=source.PENDING, phase="pending", top=self.slots)]
        inputs = Mock()
        with patch.object(source, "AUCTIONS", fingerprint({})):
            source.attach(inputs, pending, {}, {}, STAMP)
        self.assertIsNone(pending[0]["sources"])
        self.assertFalse(inputs.mock_calls)
        with self.assertRaisesRegex(ValueError, "auction_set"):
            source.historical_refs(pending, {})
        pending[0]["phase"] = "elapsed"
        with self.assertRaisesRegex(ValueError, "outcome_boundary"):
            source.historical_refs(pending, {})


class PublicationTests(TestCase):
    def test_plan_is_read_only_write_deduplicates_and_external_hash_replays(self):
        with TemporaryDirectory() as folder:
            base = Path(folder)
            settings = SimpleNamespace(warehouse=base, reports=base / "reports", state=base / "state")
            doc = dict(kind=capacity.KIND, summary=dict(admitted=False), programs=capacity._programs())
            with patch.object(capacity, "audit", return_value=doc) as replay:
                planned = capacity.plan(settings)
                self.assertFalse(planned["written"])
                for bad in (False, 1, None, "yes"):
                    with self.assertRaisesRegex(ValueError, "explicit_write"):
                        capacity.run(settings, write=bad)
                self.assertFalse(list(base.iterdir()))
                result = capacity.run(settings, write=True)
                self.assertEqual(capacity.run(settings, write=True), result)
                self.assertEqual(len(list(base.rglob("*.json"))), 1)
                digest = result["release"]["sha256"]
                self.assertEqual(digest, planned["receipt_sha256"])
                self.assertTrue(capacity.verify(settings, digest)["verified"])
                for bad in (None, "abc", "0" * 63, "../" + "0" * 64):
                    with self.assertRaisesRegex(ValueError, "external_receipt"):
                        capacity.verify(settings, bad)
                replay.return_value = doc | dict(summary=dict(admitted=True))
                with self.assertRaisesRegex(ValueError, "replay_mismatch"):
                    capacity.verify(settings, digest)
                (base / result["release"]["path"]).write_text("{}", encoding="utf-8")
                with self.assertRaises(ValueError):
                    capacity.verify(settings, digest)

    def test_cli_flags_reject_before_loading_settings(self):
        with patch.object(cli, "load_settings") as settings, contextlib.redirect_stderr(io.StringIO()):
            for args in (
                ["run"],
                ["run", "--wri"],
                ["plan", "--write"],
                ["verify"],
                ["verify", "--write", "--receipt-sha256", "0" * 64],
                ["run", "--write", "--receipt-sha256", "0" * 64],
            ):
                with self.assertRaises(SystemExit):
                    cli.main(args)
            settings.assert_not_called()
