"""The conflict review must derive each excluded key from all three frozen inputs."""

import unittest

import pandas as pd

from quant_core.month_quote_review import rebuild_rows


class QuoteConflictReviewTests(unittest.TestCase):
    def setUp(self):
        self.prices = pd.DataFrame(
            dict(
                symbol=["000001.SZ"] * 2,
                date=["20200102", "20200103"],
                trade_status=["0", "1"],
                close=[3.0] * 2,
                amount=[6, 0],
                volume=[2, 0],
            )
        )
        self.status = self.prices[["symbol", "date"]].assign(is_suspended=False)
        self.listings = pd.DataFrame(dict(symbol=["000001.SZ", "000002.SZ"], date=["20200102", "20200103"]))
        self.pool = pd.DataFrame(dict(stock_code=["000001.SZ"], trade_date=pd.to_datetime(["2020-01-02"])))
        self.facts = [dict(stock_code="000001.SZ", kind="delisted", date="2020-01-03")]

    def test_rebuild_only_conflicting_rows_after_verified_delisting(self):
        rows = rebuild_rows(self.prices, self.status, self.listings, self.pool, self.facts)
        self.assertEqual([r["trade_date"] for r in rows], ["2020-01-03"])
        self.assertFalse(rows[0]["on_trade_list"])
        self.assertFalse(rows[0]["is_suspended"])

    def test_missing_list_date_and_symbol_still_trading_block_acceptance(self):
        for listings in [self.listings.head(1), self.listings.assign(symbol="000001.SZ")]:
            with self.subTest(), self.assertRaisesRegex(ValueError, "daily_list"):
                rebuild_rows(self.prices, self.status, listings, self.pool, self.facts)

    def test_active_turnover_or_unconfirmed_delisting_remains_blocked(self):
        for prices, facts in [(self.prices.assign(volume=2), self.facts), (self.prices, [])]:
            with self.subTest(), self.assertRaisesRegex(ValueError, "quarantine"):
                rebuild_rows(prices, self.status, self.listings, self.pool, facts)
