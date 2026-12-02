from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from quant_core.auction_gap_publish import confirmed_alias, result_row
from quant_core.auction_gap_review import alias_queries
from quant_core.identity_alias import ALIAS, OLD, SECURITY_ID
from quant_core.opening_auction import FIELDS, KIND


class TargetedAuctionTests(unittest.TestCase):
    def setUp(self):
        self.day = SimpleNamespace(stock_code="000001.SZ", security_id="id", open=10.35, high=10.50,
                                   low=10.25, close=10.40, amount_cny=1000000, volume_shares=65000,
                                   is_suspended=False, identity_warning=False)
        self.row = dict(stock_code=self.day.stock_code, security_id="id", status="screen_volume_conflict",
                        auction_volume_shares=None, auction_amount_cny=None, screen_volume_as_reported="10300")
        self.ref = {"sha256":"dedicated"}

    def test_corroborated_zero_and_positive_use_reported_values(self):
        for qty, label in ((0, "no_trade"), (12414, "traded")):
            with self.subTest(qty=qty):
                old = dict(self.row)
                cash = Decimal("10.35") * qty
                self.assertEqual(result_row(old, self.day, (qty, cash), self.ref, "now", [(qty, "other")]), label)
                self.assertEqual((old["auction_volume_shares"], old["auction_amount_cny"], old["amount_basis"]),
                                 (qty, cash, "provider_reported"))
                self.assertEqual((old["confirmation_sha256"], old["screen_volume_as_reported"]), ("other", "10300"))

    def test_blank_dedicated_conflict_and_already_formal_are_protected(self):
        for pair, expected in (((None, None), "missing_value"), ((100, 1035), "dedicated_conflict"),
                               ((100, 1000), "daily_price_conflict")):
            old = dict(self.row)
            self.assertEqual(result_row(old, self.day, pair, self.ref, "now", [(0, "other")]), expected)
            self.assertEqual(old, self.row)
        with self.assertRaises(ValueError):
            result_row(dict(self.row, auction_volume_shares=0), self.day, (0, 0), self.ref, "now", [])

    def test_zero_under_later_code_requires_both_dated_pairs_and_matching_old_daily_bar(self):
        day = "2022-12-20"
        self.day.stock_code, self.day.security_id = OLD, SECURITY_ID
        reader = Mock()
        refs, records = {}, {}
        blank = dict(thscode=OLD, table={k: [None] for k in FIELDS}, time=[day])
        present = dict(thscode=ALIAS, table={k: [0] for k in FIELDS}, time=[day])
        history = dict(thscode=ALIAS, time=[day], table=dict(open=[10.35], high=[10.50],
                       low=[10.25], close=[10.40], volume=[65000]))
        for i, (method, query) in enumerate(alias_queries(day)):
            digest = str(i) * 64
            ref = dict(path=f"raw/ifind_auction_gap_review/{KIND}/{method}/{day}/{digest}.json", sha256=digest)
            refs[method] = ref
            tables = {"date_sequence": [blank, present], "history_data": [history],
                      "basic_data_service": [present]}[method]
            records[digest] = dict(provider="ifind_data_api", day=day, endpoint=method, query=query,
                                   response=dict(errorcode=0, tables=tables), received_at="now")
        reader.json.side_effect = lambda ref: records[ref["sha256"]]
        evidence = dict(day=day, original=OLD, alias=ALIAS, receipts=refs)
        actual = confirmed_alias(reader, day, self.day, {OLD}, (None, None), evidence)
        self.assertEqual(actual, ((0, 0), refs["basic_data_service"], "now"))
        self.assertIsNone(confirmed_alias(reader, day, self.day, {OLD}, (1, 10.35), evidence))
        history["table"]["volume"] = [64900]
        with self.assertRaises(ValueError):
            confirmed_alias(reader, day, self.day, {OLD}, (None, None), evidence)
