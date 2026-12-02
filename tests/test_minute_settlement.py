"""Offline tests for closed minute calls, historical evidence and waking a quota wait."""

from datetime import datetime
from http.client import IncompleteRead
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.request import Request

from test_bulk_capacity import Clock, IsolatedCase
from quant_core.bulk_month import fingerprint
from quant_core.minute_evidence import billing_today
from quant_core.minute_job import resume_recorded_wait
from quant_core.minute_settlement import settle_minute_timeouts
from quant_core.minute_source import parameters
from quant_core.provider import PandaDataProvider, _MeasuredOpener
from quant_core.published_experiments import PublicationReader
from quant_core.request_control import (
    BILLING_TIMEZONE,
    MODULE_METER_VERSION,
    MarketModulePolicy,
    RequestController,
)


class MinuteSettlementTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.clock = Clock()
        self.controller = RequestController(
            self.settings,
            clock=self.clock.time,
            sleep=self.clock.sleep,
            market_policy=MarketModulePolicy(response_cap_bytes=100, daily_budget_bytes=1000),
        )
        self.billing_day = datetime.fromtimestamp(self.clock.now, BILLING_TIMEZONE).date().isoformat()

    def test_successful_minute_day_reports_zero_settled_timeouts(self):
        request = self.controller.acquire(5, "business", "stock_minute")
        self.controller.finish(request, 20, None)
        usage = billing_today(self.settings, self.billing_day)["modules"]["stock_minute"]
        self.assertEqual((usage["transfers"], usage["settled_timeouts"]), (1, 0))

    def test_closed_body_counts_fragments_before_timeout_and_partial_read(self):
        for error, expected in ((TimeoutError(), 3), (IncompleteRead(b"xy"), 5)):
            with self.subTest(error=type(error)):
                raw = Mock(headers={})
                raw.read1.side_effect = [b"abc", error]
                provider = PandaDataProvider(self.settings)
                provider._active_method = "get_stock_min_post"
                provider._control = self.controller
                opener = _MeasuredOpener(SimpleNamespace(open=lambda *a, **kw: raw), provider)
                response = opener.open(Request("https://example.invalid", data=b"test"))
                with self.assertRaises(type(error)):
                    response.read(12)
                provider._finish_transfers(category="network_or_timeout")
                raw.close.assert_called_once()
                (metric,) = provider.transfer_metrics()
                with self.controller._connection() as db:
                    actual = db.execute(
                        "select response_bytes,finished,category from network_attempts where attempt_id=?",
                        [metric["request_id"]],
                    ).fetchone()
                self.assertEqual(actual, (expected, True, "network_or_timeout"))

    def test_replay_requires_event_tracker_and_ledger_and_preserves_active_or_conflicting_reservations(
        self,
    ):
        folder = self.settings.reports / "sample_job"
        (folder / "attempts").mkdir(parents=True)
        active = self.controller.acquire(5, "business", "stock_minute")
        eligible = []
        for index, amount in enumerate((0, 7, 3), 1):
            rid = self.controller.acquire(10, "business", "stock_minute")
            self.controller.finish(rid, amount, "network_or_timeout")
            method = "get_stock_min"
            params = parameters(method, [f"{index:06d}.SZ"], "2025-03-03")
            key = fingerprint([method, params])
            stamp = datetime.fromtimestamp(self.clock.now + 1, BILLING_TIMEZONE)
            data = dict(category="network_or_timeout", response_body_bytes=amount, transfer_ids=[rid])
            event = dict(
                day="2025-03-03",
                request_key=key,
                attempt=1,
                symbols=1,
                method=method,
                params=params,
                phase="request_failure",
                updated_at=stamp.isoformat(),
                **data,
            )
            with (folder / "events.jsonl").open("a", encoding="utf8") as f:
                f.write(json.dumps(event) + "\n")
            if index == 3:
                data["response_body_bytes"] = 17
                conflicting = rid
            else:
                eligible.append(rid)
            (folder / "attempts" / (key + ".json")).write_text(
                json.dumps([dict(at=stamp.isoformat(), **data)]), encoding="utf8"
            )
        preview = settle_minute_timeouts(self.settings, folder, self.billing_day)
        self.assertEqual((preview["releasable_bytes"], preview["released_bytes"]), (195, 0))
        actual = settle_minute_timeouts(self.settings, folder, self.billing_day, write=True)
        self.assertEqual(
            (actual["settled_now"], actual["measured_bytes"], actual["released_bytes"]), (2, 7, 195)
        )
        self.assertEqual({r["request_id"] for r in actual["unresolved"]}, {active, conflicting})
        replay = settle_minute_timeouts(self.settings, folder, self.billing_day, write=True)
        self.assertEqual(
            (replay["settled_now"], replay["released_bytes"], replay["settlement_reports"]),
            (0, 0, actual["settlement_reports"]),
        )
        saved = PublicationReader(self.settings).json(actual["settlement_reports"][0])
        self.assertEqual({r["request_id"] for r in saved["matched"]}, set(eligible))
        usage = billing_today(self.settings, self.billing_day)["modules"]["stock_minute"]
        self.assertEqual(
            (
                usage["transfers"],
                usage["response_bytes"],
                usage["unfinished_reserved_bytes"],
                usage["unfinished_transfers"],
                usage["settled_timeouts"],
            ),
            (4, 10, 202, 2, 2),
        )

    def test_wait_ends_after_reconciliation_before_midnight_without_making_a_request(self):
        folder = self.settings.reports / "wait_job"
        folder.mkdir(parents=True)
        wake = datetime.fromtimestamp(self.clock.now + 800, BILLING_TIMEZONE)
        prior = dict(
            phase="waiting_quota",
            category="client_daily_limit",
            quota_module="stock_minute",
            quota_meter=MODULE_METER_VERSION,
            resume_at=wake.isoformat(),
            pid=1234,
        )
        controller = Mock()
        controller.market_request_fits_today.side_effect = [False, True]
        with (
            patch("quant_core.minute_job.time.time", side_effect=self.clock.time),
            patch("quant_core.minute_job.time.sleep", side_effect=self.clock.sleep),
        ):
            resume_recorded_wait(folder, prior, controller)
        self.assertEqual(self.clock.waited, 60)
        controller.acquire.assert_not_called()
