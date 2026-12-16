"""Signal-day linkage tests use temporary DuckDB files and artificial security keys."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core import premarket_signal_quality as quality
from quant_core.infra.database import memory_database
from quant_core.infra.parquet import parquet_new


class LinkTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.s = SimpleNamespace(warehouse=self.root, reports=self.root / "reports")
        self.db = self.enterContext(memory_database())
        self.day = "2026-01-05"
        self.codes = [f"F{i}" for i in range(10)]
        self.market = pd.DataFrame(dict(stock_code=self.codes, trade_date=pd.Timestamp(self.day),
                                        close=10., is_st=[False]*9+[True], is_suspended=False,
                                        finance_checked_at="a", trade_observed_at="b"))
        self.panel = pd.DataFrame(dict(stock_code=self.codes, trade_date=self.day, allowed_board=[True]*8+[False, True],
                                       eligible=[True]*7+[False]*3, trade_admitted=False))
        self.count = 0
        rows = []
        for i, code in enumerate(self.codes):
            for adj in ("plain", "post"):
                rows.append(dict(stock_code=code, trade_date=pd.Timestamp(self.day), adjustment=adj,
                                 security_id=code, is_suspended=False, version="v", ref_close=10.,
                                 status="daily_price_difference" if i in (7, 8) else "accepted"))
        self.cover = pd.DataFrame(rows)
        self.top = [dict(stock_code=c) for c in self.codes[:6]] * 4
        self.db.execute("""
          create temp table checks as
          select 'F'||i as stock_code,'F'||i as security_id,1000 lo,1000 hi,i=6 unverified,
            case when i!=6 then 50 end shares,
            case when i=6 then null when i=1 and j=0 then 500 when i=2 and j=0 then 50 else 0 end delta
          from range(10)t(i) cross join range(240)u(j) where i not in (7,8)""").fetchall()

    def save(self, frame):
        self.count += 1
        path = self.root / f"synthetic-{self.count}.parquet"
        parquet_new(frame, path)
        return path

    def overlap(self):
        return quality._overlap(self.db, self.save(self.panel), self.save(self.market),
                                self.save(self.cover), dict(version="v"), self.day, 10)

    def test_scope_rank_repeats_unknowns_and_exact_thresholds(self):
        groups = quality._summaries(self.overlap(), self.top, 7)
        self.assertEqual([groups[k]["security_days"] for k in quality.SCOPES], [10, 8, 7, 6])
        self.assertEqual(groups["all"]["price_conflicts"], 2)
        self.assertEqual(groups["all"]["active"], 7 * 240)
        self.assertEqual(groups["candidates"]["units_missing"], 1)
        self.assertEqual(groups["candidates"]["active_sessions"], 6)
        self.assertEqual(groups["top_unique"]["rank_slots"], 24)
        self.assertEqual(groups["top_unique"]["one_percent"], 1)
        self.assertEqual(groups["top_unique"]["one_fen"], 2)
        self.assertEqual(groups["top_unique"]["over_yuan"], 1)
        self.assertEqual(groups["board_non_st"]["price_conflicts"], 1)
        self.assertEqual(quality._totals([dict(groups=groups)] * 2)["all"]["security_days"], 20)

    def test_unrelated_financial_times_are_recorded_but_market_changes_block(self):
        old = self.save(self.market)
        self.market.loc[2, "finance_checked_at"] = "later"
        self.assertEqual(quality._diff(self.db, old, self.save(self.market)), {"finance_checked_at": 1})
        for key, value in (("close", 11.), ("trade_observed_at", "late"), ("stock_code", "different")):
            with self.subTest(key=key):
                other = self.market.copy()
                other.loc[3, key] = value
                with self.assertRaisesRegex(ValueError, "different_daily_values"):
                    quality._diff(self.db, old, self.save(other))
        with self.assertRaisesRegex(ValueError, "different_daily_schema"):
            quality._diff(self.db, old, self.save(self.market.drop(columns="is_st")))

    def test_different_identity_or_missing_status_cannot_be_counted_as_no_difference(self):
        self.cover.loc[0, "security_id"] = "other"
        with self.assertRaisesRegex(ValueError, "incomplete_link"):
            self.overlap()
        self.cover.loc[0, "security_id"] = self.codes[0]
        self.market["is_st"] = self.market.is_st.astype("boolean")
        self.market.loc[0, "is_st"] = pd.NA
        with self.assertRaisesRegex(ValueError, "incomplete_link"):
            self.overlap()

    def test_omitting_or_duplicating_a_security_day_fails_even_if_length_matches(self):
        self.cover.loc[0, "stock_code"] = self.codes[1]
        with self.assertRaisesRegex(ValueError, "incomplete_link"):
            self.overlap()

    def test_unknown_slots_or_admitted_orders_are_refused(self):
        frame = self.overlap()
        self.top[2] = dict(stock_code="absent")
        with self.assertRaisesRegex(ValueError, "unexpected_candidate"):
            quality._summaries(frame, self.top, 7)
        self.panel.loc[1, "trade_admitted"] = True
        with self.assertRaisesRegex(ValueError, "incomplete_link"):
            self.overlap()

    def test_preview_does_not_write_and_replay_does_not_repair(self):
        groups = quality._summaries(self.overlap(), self.top, 7)
        days = [dict(day=str(i), groups=groups, daily="a", minute_day="a") for i in range(22)]
        doc = dict(kind=quality.KIND, sources=quality._sources(), days=days,
                   totals=quality._totals(days), **quality.FLAGS)
        with patch.object(quality, "_compute", return_value=doc):
            self.assertIsNone(quality.status(self.s))
            self.assertIsNone(quality.run(self.s)["receipt"])
            self.assertFalse(self.s.reports.exists())
            with self.assertRaisesRegex(ValueError, "mode"):
                quality.run(self.s, write="false")
            result = quality.run(self.s, write=True)
            self.assertEqual(quality.status(self.s), result)
            digest = result["receipt"]["sha256"]
            self.assertEqual(quality.run(self.s, receipt_sha256=digest), result)
            with self.assertRaisesRegex(ValueError, "mode"):
                quality.run(self.s, write=True, receipt_sha256=digest)
        with patch.object(quality, "_compute", return_value=doc | dict(reranked=True)):
            with self.assertRaisesRegex(ValueError, "replay"):
                quality.run(self.s, receipt_sha256=digest)
        with patch.object(quality, "_sources", return_value={}):
            with self.assertRaisesRegex(ValueError, "stale_release"):
                quality.status(self.s)
