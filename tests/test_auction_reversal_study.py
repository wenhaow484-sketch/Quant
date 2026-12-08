import importlib.util
from pathlib import Path
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import duckdb
import numpy as np
import pandas as pd

source = Path(__file__).resolve().parents[1] / "research" / "auction_reversal" / "study.py"
spec = importlib.util.spec_from_file_location("auction_reversal_study", source)
study = importlib.util.module_from_spec(spec)
spec.loader.exec_module(study)


def example_daily():
    days = pd.bdate_range("2025-01-02", periods=65).strftime("%Y-%m-%d")
    frame = pd.DataFrame({
        "session": range(len(days)), "trade_date": days, "stock_code": "600001.SH",
        "security_id": "600001.SH", "entry_candidate": True, "is_st": False, "is_suspended": False,
        "identity_warning": False, "units_verified": True, "trade_status_native": "0",
        "open": 10.0, "low": 9.8, "close": 10.0, "pre_close": 10.0, "limit_up": 11.0,
        "volume_shares": 3_000_000, "amount_cny": 30_000_000,
        "auction_price": 10.0, "auction_volume_shares": 10_000.0, "auction_clock_ok": False,
    })
    frame.loc[63, ["close", "volume_shares"]] = [11.0, 4_500_000]
    frame.loc[64, ["pre_close", "auction_price", "auction_volume_shares"]] = [11.0, 11.11, 20_000]
    return frame


def candidates(frame):
    end = frame.trade_date.iloc[-1]
    with duckdb.connect() as db:
        db.register("daily", frame)
        return study.event_candidates(db, end, end)


class AuctionReversalStudyTests(unittest.TestCase):
    def test_thresholds_only_use_completed_sessions_and_final_auction(self):
        frame = example_daily()
        frame.loc[64, ["close", "volume_shares", "amount_cny", "units_verified"]] = [1.0, 0, 0, False]
        row = candidates(frame).iloc[0]
        self.assertEqual(row.daily_volume_ratio, 1.5)
        self.assertEqual(row.auction_ratio, 2.0)
        # 分母漏了一天不能用更久以前的报价替代；已核准的零竞价则计入分母。
        frame.loc[52, "auction_volume_shares"] = np.nan
        self.assertTrue(candidates(frame).empty)
        frame.loc[52, "auction_volume_shares"] = 0
        self.assertGreater(candidates(frame).iloc[0].auction_ratio, 2.0)
        self.assertTrue(candidates(frame.drop(index=52)).empty)

    def test_one_price_limit_and_price_outside_band_are_excluded(self):
        frame = example_daily()
        for index, col, value in [(63, "low", 11), (64, "auction_price", 11.12),
                                  (63, "is_st", True), (64, "is_st", True)]:
            with self.subTest(index=index, col=col):
                changed = frame.copy()
                changed.loc[index, col] = value
                self.assertTrue(candidates(changed).empty)

    def test_reseal_requires_three_distinct_traded_minutes_in_order(self):
        bars = pd.DataFrame({"close": 11.0, "volume_shares": 100, "low": 10.0},
                            index=study.MINUTE_LABELS)
        self.assertFalse(study.resealed_on_minutes(bars, 11))
        bars.loc["10:15", "close"] = 10.98
        self.assertTrue(study.resealed_on_minutes(bars, 11))
        bars.loc["10:15", "volume_shares"] = 0
        self.assertFalse(study.resealed_on_minutes(bars, 11))
        self.assertIsNone(study.resealed_on_minutes(bars.iloc[1:], 11))

    def test_post_auction_quote_and_unavailable_exit(self):
        day = "2025-06-10"
        bars = pd.DataFrame({
            "bar_time": pd.to_datetime([f"{day} 09:{minute}" for minute in (31, 32, 33, 34)]),
            "security_id": "600001.SH", "low": [8, 10, 10.1, 10], "high": [12, 10, 10.1, 10.4],
            "close": [9, 10, 10.1, 10.4], "volume_shares": [1000, 1000, 1000, 0],
            "amount_cny": [9000, 10000, 10100, 0],
        })
        bars.attrs["release_sha256_by_day"] = {day: "inputs"}
        row = SimpleNamespace(trade_date=day, security_id="600001.SH", entry_code="600001.SH")
        with patch.object(study.data_api, "read_minute", return_value=bars):
            quotes = study.minute_values(None, row, {"minutes": {}})
        self.assertEqual(quotes["vwap_0932"], 10)
        self.assertTrue(np.isnan(quotes["vwap_0934"]))
        frame = pd.DataFrame([dict(**quotes, post_chain="a", exit_chain="a",
                                   auction_price=10, daily_open=10, exit_auction=5.5, exit_daily_open=5.5,
                                   entry_open_post=10, exit_open_post=11, exit_limit_down=4.5,
                                   reference_price=10, auction_ratio=2, day_close=10)])
        self.assertAlmostEqual(study.outcomes(frame.copy()).quote_return.iloc[0], 0.1)
        for change in ({"exit_auction": np.nan}, {"exit_chain": None}):
            self.assertTrue(study.outcomes(frame.assign(**change)).quote_return.isna().all())
