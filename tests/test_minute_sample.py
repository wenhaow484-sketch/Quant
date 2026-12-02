import sys
import unittest
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research" / "minute_opening_review"))
from ifind_data import COUNT
from quant_core.minute_opening import session
from sample_comparison import combine_opening, compare_stock, estimates


class MinuteSampleTests(unittest.TestCase):
    def test_opening_alignment_preserves_market_time_and_two_source_values(self):
        day, code = "2026-10-12", "000001.SZ"
        grid = session(day)
        table = {p: [2.0] * 240 for p in ("open", "high", "low", "close")}
        table.update(volume=[100] + [0] * 239, amount=[200.0] + [0.0] * 239)
        hf = dict(thscode=code, time=grid.strftime("%Y-%m-%d %H:%M").tolist(), table=table)
        auction = {p: [1.9, 2.0] for p in ("open", "high", "low", "close")}
        auction.update(volume=[100, 100], amount=[190.0, 200.0])
        opening = dict(thscode=code, time=[day + " 09:30", day + " 09:31"], table=auction)
        combined, missing, pre_volume = combine_opening(day, hf, opening)
        self.assertIsNone(missing)
        self.assertEqual(pre_volume, 100)
        self.assertEqual(
            [combined["table"][k][0] for k in ("open", "high", "low", "close", "volume", "amount")],
            [1.9, 2.0, 1.9, 2.0, 200, 390],
        )
        self.assertEqual(hf["table"]["volume"][0], 100)
        raw = pd.DataFrame(combined["table"]).assign(
            symbol=code,
            date="20261012",
            minute=grid.strftime("%H%M%S"),
            datetime=grid.strftime("%Y-%m-%d %H:%M:%S"),
            num_trades=[3] + [0] * 239,
        )
        count = {"table": {COUNT: [3]}}
        literal = compare_stock(day, code, raw, hf, count)
        self.assertEqual(
            (literal["price_or_volume"], literal["volume"], literal["daily_count_delta"]), (1, 1, 0)
        )
        matched = compare_stock(day, code, raw, combined, count)
        self.assertEqual((matched["price_or_volume"], matched["material"], matched["cash_raw"]), (0, 0, 0))
        auction["volume"][1] = 99
        self.assertIsNone(combine_opening(day, hf, opening)[0])

    def test_weighting_counts_security_days_separately_from_minutes(self):
        rows = []
        for ex, pop, matched in (("SH", 900, [1, 0]), ("SZ", 100, [0, 0])):
            for x in matched:
                rows.append(
                    dict(
                        exchange=ex,
                        population=pop,
                        weight=pop / 2,
                        day="2026-10-12",
                        valid=True,
                        group="random",
                        price=x,
                    )
                )
        result = estimates(rows, "price")
        self.assertAlmostEqual(result["day_rate"], 0.45)
        self.assertAlmostEqual(result["minute_rate"], 0.45 / 240)
        self.assertEqual((result["days"], result["minutes"]), (1, 1))


if __name__ == "__main__":
    unittest.main()
