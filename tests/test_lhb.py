from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import duckdb
import pandas as pd

from quant_core.lake import parquet_new
from quant_core.lhb_catalog import catalog, publish_month, query, verify
from quant_core.lhb_collect import Collector, START, END, folder, plan
from quant_core.lhb_quality import quality_day
from quant_core.lhb_source import DETAIL, FIELDS, LIST, business_failure, get_receipt, parameters
from quant_core.lhb_recheck import merge_supplements
from quant_core.market_factor_store import update_pointer, write_object
from quant_core.market_month import file_reference
from quant_core.request_control import (
    FUND_MODULE,
    MarketModulePolicy,
    RequestController,
    RequestControlError,
    RequestPolicy,
    quota_module,
)


def make_frame(method, rows):
    return pd.DataFrame.from_records(rows, columns=FIELDS[method])


def sample(day, reason="换手", *, method=LIST):
    compact = day.replace("-", "")
    if method == LIST:
        return make_frame(
            LIST, [("600099.SH", compact, "T", reason, 10.0, 20.0, None, None, None, None, compact, compact)]
        )
    return make_frame(
        DETAIL,
        [
            ("600099.SH", compact, "T", reason, side, number, "同名机构", 4.0, 2.0)
            for side, number in (("sell", 1), ("sell", 4), ("cum", 1))
        ],
    )


class LhbTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.s = SimpleNamespace(
            warehouse=root,
            state=root / "state",
            raw=root / "raw",
            reports=root / "reports",
            core=root / "core",
            data_root=root,
        )
        self.s.state.mkdir()

    def capture(self, day, *, method, reason="换手", refresh=False):
        frame = sample(day, reason, method=method)
        provider = Mock()
        provider.meta = {
            "sdk_version": "1.0.4",
            "gateway": "https://example.invalid",
            "source_hashes": {"readers/market_reference_reader.py": "a" * 64},
        }
        provider.last_metrics = {"responses": [{"request_id": "rev2" if refresh else "rev1"}]}
        provider.receive.return_value = (frame, frame.to_json().encode(), {"http_status": 200})
        rr = get_receipt(self.s, method, day, provider=provider, refresh=refresh)
        again = get_receipt(self.s, method, day)
        self.assertEqual(rr, again)
        provider.receive.assert_called_once()
        return rr

    def month(self, day, *, reason="换手", refresh=False):
        pool = pd.DataFrame({"trade_date": [day], "stock_code": ["600099.SH"], "security_id": ["stable"]})
        file = self.s.core / ("pool" + day + ".parquet")
        if not file.exists():
            parquet_new(pool, file)
        source = dict(
            kind="auction",
            expected=1,
            ref=write_object(
                self.s,
                self.s.reports / "pool",
                dict(trade_date=day, expected=1, data=file_reference(self.s, file)),
            ),
        )
        day_spec = dict(
            universe=source,
            receipts={m: self.capture(day, method=m, reason=reason, refresh=refresh)[0] for m in FIELDS},
        )
        return write_object(
            self.s,
            self.s.reports / "captures",
            dict(month=day[:7], days={day: day_spec}, pilot={"trial": "synthetic"}),
        )

    def test_window_same_name_and_cumulative_survive_and_revisions_merge(self):
        a, b = "2025-01-02", "2025-01-03"
        ref = self.month(a)
        got = publish_month(self.s, a[:7], ref)
        self.assertEqual(got, {"lhb_events": 1, "lhb_seats": 3, "lhb_coverage": 2})
        self.assertEqual(got, publish_month(self.s, a[:7], ref))
        publish_month(self.s, b[:7], self.month(b))
        publish_month(self.s, a[:7], self.month(a, reason="不同原因", refresh=True))
        publish_month(self.s, a[:7], ref)
        result = query(self.s, symbol="600099", first=a, last=b)
        self.assertEqual({r["reason"] for r in result["events"] if str(r["trade_date"]) == a}, {"不同原因"})
        self.assertEqual(len(result["seats"]), 6)
        self.assertEqual({r["rank"] for r in result["seats"] if r["side"] == "sell"}, {1, 4})
        self.assertTrue(
            all(r["event_match"] == "matched" and r["available_at"] is None for r in result["seats"])
        )
        with catalog(self.s) as db:
            self.assertEqual(db.execute("select count(*) from lhb_month_history").fetchall(), [(2,)])
        with patch("quant_core.lhb_collect.plan", return_value={"days": {a: {}, b: {}}}):
            self.assertEqual(verify(self.s, a, b)["verified_interface_days"], 4)

    def test_ambiguous_reason_cross_year_and_unverified_empty(self):
        day = "2025-01-02"
        ls = sample(day)
        second = ls.copy()
        second.loc[0, "start_date"] = "20241230"
        seats = sample(day, method=DETAIL)
        rec = {
            m: ({"sha256": "a" * 64}, {"observed_at": "2026-01-01T00:00:00Z", "wire_bytes": 8})
            for m in FIELDS
        }
        group = quality_day(day, {"600099.SH": "stable"}, {LIST: pd.concat([ls, second]), DETAIL: seats}, rec)
        self.assertEqual(len({r["event_id"] for r in group["lhb_events"]}), 2)
        self.assertTrue(
            all(r["event_id"] is None and r["event_match"] == "ambiguous" for r in group["lhb_seats"])
        )
        empty = quality_day(day, {}, {m: make_frame(m, []) for m in FIELDS}, rec)
        self.assertTrue(all(r["state"] == "empty_unverified" for r in empty["lhb_coverage"]))

    def test_strict_queries_and_separate_shared_quota(self):
        for m in (*FIELDS, "get_margin", "get_hsgt_hold", "get_stock_flow"):
            self.assertEqual(quota_module(m), FUND_MODULE)
        self.assertEqual(parameters(DETAIL, "2025-01-02"), {"start_date": "20250102", "end_date": "20250102"})
        with self.assertRaises(ValueError):
            parameters(LIST, "2025-01-02", ["800000.BJ"])
        policy = RequestPolicy(requests_per_minute=2)
        market = MarketModulePolicy(daily_budget_bytes=101, response_cap_bytes=50)
        meter = RequestController(
            self.s, policy, clock=lambda: 1000, sleep=lambda _: None, market_policy=market
        )
        i = meter.acquire(300, "business", FUND_MODULE)
        meter.finish(i, 60)
        self.assertEqual(meter.policy_for(FUND_MODULE).requests_per_minute, 300)
        self.assertFalse(meter.market_request_fits_today(FUND_MODULE))
        self.assertTrue(meter.market_request_fits_today("stock_daily"))
        self.assertEqual(meter.summary()["estimated_bytes_by_module"][FUND_MODULE], 60)

    def test_account_preflight_counts_unfinished_other_modules_and_blocks_until_midnight(self):
        from datetime import datetime
        from quant_core.request_control import BILLING_TIMEZONE

        now = [datetime(2026, 12, 1, 23, 59, 0, tzinfo=BILLING_TIMEZONE).timestamp()]
        policy = MarketModulePolicy(daily_budget_bytes=200, response_cap_bytes=50)
        account = MarketModulePolicy(daily_budget_bytes=101, requests_per_minute=2, response_cap_bytes=50)

        def controller():
            return RequestController(
                self.s,
                RequestPolicy(response_cap_bytes=50, external_reserve_bytes=0),
                clock=lambda: now[0],
                market_policy=policy,
                account_policy=account,
            )

        one = controller()
        transfer = one.acquire(1, "business", "stock_minute")
        two = controller()
        self.assertFalse(two.market_request_fits_today(FUND_MODULE))
        one.finish(transfer, 30)
        auth = two.acquire(1, "authentication", "other")
        two.finish(auth, 1)
        with self.assertRaises(RequestControlError) as err:
            one.acquire(1, "business", FUND_MODULE)
        self.assertEqual(err.exception.category, "client_rate_limit")
        self.assertEqual(one.next_retry_at("client_rate_limit", FUND_MODULE), now[0] + 60)
        one.note_account_day_limit(now[0])
        self.assertFalse(two.market_request_fits_today("stock_daily"))
        now[0] += 61
        self.assertTrue(two.market_request_fits_today("stock_daily"))

    def test_500009_replays_without_authentication(self):
        import json
        import time
        from datetime import datetime, timezone
        from quant_core.lhb_collect import folder
        from quant_core.provider import ProviderError

        self.s.config_path = self.s.data_root / "test.toml"
        self.s.config_path.write_bytes(b"")
        root = folder(self.s)
        root.mkdir(parents=True)
        failure = business_failure(b'{"code":500009}')
        self.assertEqual(failure, {"category": "supplier_daily_limit", "code": "500009"})
        at = datetime.now(timezone.utc).isoformat()
        (root / "attempts.jsonl").write_text(
            json.dumps(dict(category=failure["category"], at=at, business_error=failure)) + "\n"
        )
        with ExitStack() as stack, patch("quant_core.lhb_collect.LhbProvider") as provider:
            first = Collector(self.s, stack, wait=False)
            self.assertGreater(first.hold_until, time.time())
            with self.assertRaises(ProviderError):
                Collector(self.s, stack, wait=False).get(LIST, "2023-01-03")
            provider.assert_not_called()

    def test_supplement_adds_new_keys_and_exposes_conflicts_and_placeholders(self):
        day = "2025-01-02"
        base = sample(day, method=DETAIL).iloc[:1].copy()
        extra = sample(day, method=DETAIL)
        extra.loc[0, "b_value"] = 12
        ref, rec = self.capture(day, method=DETAIL)
        token = {"sha256": "b" * 64}
        sub = dict(rec, params=parameters(DETAIL, day, ["600099.SH"]))
        with (
            duckdb.connect() as db,
            patch("quant_core.lhb_recheck.PublicationReader") as reader,
            patch("quant_core.lhb_recheck.read_frame", return_value=extra),
        ):
            reader.return_value.json.return_value = sub
            result, updated = merge_supplements(self.s, db, base, ref, dict(rec, rows=1), [token])
            self.assertEqual(
                (len(result), updated["supplement_rows"], updated["supplement_conflicts"]), (3, 2, 1)
            )
            self.assertEqual(result.iloc[0].b_value, 4)
            self.assertEqual(result.iloc[1]["__receipt"], "b" * 64)
        for name in ("side", "agency", "rank", "b_value", "s_value"):
            base[name] = None
        recs = {m: (ref, rec) for m in FIELDS}
        group = quality_day(day, {"600099.SH": "stable"}, {LIST: sample(day), DETAIL: base}, recs)
        self.assertEqual(group["lhb_seats"][0]["row_kind"], "source_placeholder")
        self.assertEqual(group["lhb_coverage"][1]["state"], "seat_fields_unavailable")

    def test_cached_corruption_is_not_silently_downloaded(self):
        day = "2025-01-02"
        _, rec = self.capture(day, method=LIST)
        (self.s.warehouse / rec["wire"]["path"]).write_bytes(b"broken")
        with self.assertRaises(ValueError):
            get_receipt(self.s, LIST, day)

    def test_partial_refresh_reuses_the_same_daily_universe_as_initial_history(self):
        day = "2025-01-02"
        dates = {day: {"kind": "auction", "ref": {"sha256": "a" * 64}}}
        plans = folder(self.s) / "plans"
        ref = write_object(self.s, plans / "objects", dict(first=START, last=END, days=dates))
        update_pointer(plans / (START + "_" + END + ".json"), ref)
        with patch("quant_core.lhb_collect.published_universes") as current:
            self.assertEqual(plan(self.s, "20250102", "2025-01-02")["days"], dates)
            current.assert_not_called()
