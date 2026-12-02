from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import duckdb
import pandas as pd

from quant_core.auction_screen_publish import agreement, population_estimates
from quant_core.auction_screen_review import allocation


class ScreenerAuctionReviewTests(unittest.TestCase):
    def test_proportional_allocation_is_exact_and_stable(self):
        groups = {"c": 10, "a": 10, "b": 10}
        self.assertEqual(allocation(groups, 5), {"a": 2, "b": 2, "c": 1})
        self.assertEqual(allocation(groups, 30), groups)
        with self.assertRaises(ValueError):
            allocation(groups, 31)

    def test_census_and_sample_are_weighted_by_population_and_unknown_is_not_a_mismatch(self):
        strata = [dict(recent=False,stratum="old",population=100,sample=10),
                  dict(recent=True,stratum="new",population=10,sample=10)]
        scores = [dict(recent=False,stratum="old",requested=10,compared=10,same_activity=9,same_shares=8),
                  dict(recent=True,stratum="new",requested=10,compared=10,same_activity=10,same_shares=10)]
        self.assertAlmostEqual(population_estimates(strata,scores)["same_shares"]["estimate"],90/110)
        scores[0]["compared"] = 9
        estimate = population_estimates(strata,scores)["same_shares"]
        self.assertNotIn("estimate",estimate)
        self.assertAlmostEqual(estimate["assuming_unknown_agree"],100/110)

    def test_unknown_is_excluded_and_false_entries_are_counted_in_both_directions(self):
        with TemporaryDirectory(dir=Path.cwd()) as tmp, duckdb.connect() as db:
            receipt, formal = [], []
            # Both positive/equal, both positive/different, false positive,
            # false negative, both zero and a missing 09:30 row.
            for i, (shown, shares) in enumerate(((20000,20000),(21000,20500),(30000,0),
                                                  (0,150),(0,0),(40000,None))):
                code, digest, channel = str(i), "raw"+str(i), "high_frequency"
                status = "screen_only_unconfirmed" if shares is None else "traded" if shares else "no_trade"
                receipt.append(dict(day="2026-05-14",code=code,shown=shown,shares=shares,kind=status,
                                    digest=digest,channel=channel,recent=True,stratum="2026/test"))
                formal.append(dict(trade_date="2026-05-14",stock_code=code,status=status,
                    auction_price=10 if shares else None,auction_amount_cny=None if shares is None else shares*10,
                    auction_volume_shares=shares,amount_basis="shares_times_unadjusted_open" if shares
                    else "zero_from_reported_volume" if shares==0 else None,raw_sha256=digest,source_channel=channel,
                    screen_volume_as_reported=str(shown),screen_raw_sha256="screen",screen_amount_as_reported=str(shown*10)))
            path = Path(tmp)/"reported.parquet"
            db.from_df(pd.DataFrame(receipt)).to_parquet(str(path))
            db.register("formal",pd.DataFrame(formal))
            counts = agreement(db,path,"formal",6,5)["total"]
            self.assertEqual((counts["compared"],counts["source_unknown"],counts["same_activity"],
                              counts["same_shares"],counts["false_positive"],counts["false_negative"]),
                             (5,1,3,2,1,1))
            formal[0]["raw_sha256"] = "wrong"
            db.register("formal",pd.DataFrame(formal))
            with self.assertRaisesRegex(ValueError,"receipts_disagree"):
                agreement(db,path,"formal",6,5)
