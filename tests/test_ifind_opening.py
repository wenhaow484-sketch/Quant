from pathlib import Path
import sys
import unittest

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research" / "minute_opening_review"))
from ifind_compare import amount_basis, compare
from ifind_data import COUNT
from disputed_minutes import snapshot_at, check_full_snapshot_amount
from quant_core.minute_opening import session
from quant_core.minute_preferred import preferred_bars


class OpeningComparisonTests(unittest.TestCase):
    def test_source_preference_keeps_counts_even_when_adjacent_minute_is_empty(self):
        day, code = "2025-03-03", "000001.SZ"
        grid = session(day)
        raw = pd.DataFrame(dict(symbol=code, date="20250303", datetime=grid.strftime("%Y-%m-%d %H:%M:%S"),
                                minute=grid.strftime("%H%M%S"), open=1.0, high=1.0, low=1.0, close=1.0,
                                volume=[0, 200] + [0]*238, amount=[0, 400] + [0]*238,
                                num_trades=[0, 3] + [0]*238))
        prices = dict(open=2.0, high=2.0, low=2.0, close=2.0)
        table = dict(thscode=code, time=grid.strftime("%Y-%m-%d %H:%M").tolist(),
                     table={k:[v]*240 for k,v in prices.items()} |
                           dict(volume=[200]+[0]*239, amount=[400]+[0]*239))
        row = dict(stock_code=code, ifind_daily_ohlc=prices, ifind_daily_volume=200, ifind_daily_amount=400,
                   ifind_daily_trades=3, daily_trades=3, volume_difference_minutes=2)
        saved = preferred_bars(day, row, raw, table)
        self.assertEqual(list(saved.num_trades[:2]), [0, 3])
        self.assertEqual(list(saved.volume[:2]), [200, 0])
        self.assertEqual(list(saved.num_trades_timing_diff), [True, True] + [False]*238)
        self.assertTrue(saved.close.eq(2.0).all() and raw.close.eq(1.0).all())
        with self.assertRaisesRegex(ValueError, "reconcile"):
            preferred_bars(day, row | {"ifind_daily_trades": 4}, raw, table)
        with self.assertRaisesRegex(ValueError, "keys"):
            preferred_bars(day, row, raw, table | {"time":table["time"][::-1]})

    def test_snapshot_minute_boundary_and_closing_auction(self):
        clock = pd.DatetimeIndex(["2026-11-27 09:30:59", "2026-11-27 09:31:00", "2026-11-27 15:00:00"])
        snap = pd.DataFrame(dict(open=2.0, high=2.0, low=2.0, latest=2.0,
                                 volume=[100, 200, 300], amount=[200.5, 399.5, 600.0]), index=clock)
        p = pd.DataFrame(dict(volume=[100, 100, 100], amount=[200.0, 200.0, 200.0]),
                         index=pd.DatetimeIndex(["2026-11-27 09:31", "2026-11-27 09:32", "2026-11-27 15:00"]))
        self.assertEqual(snapshot_at(snap, p.index[0])["volume"], 100)
        self.assertEqual(snapshot_at(snap, p.index[-1])["volume"], 300)
        proof = check_full_snapshot_amount(p, snap)
        self.assertEqual((proof["ties_below"], proof["ties_above"]), (1, 1))
        snap.loc[clock[0], "amount"] = 200.51
        self.assertIsNone(check_full_snapshot_amount(p, snap))
        snap.loc[clock[0], "amount"] = 200.5
        snap.loc[clock[1], "volume"] = 201
        self.assertIsNone(check_full_snapshot_amount(p, snap))

    def test_amount_requires_the_same_rule_at_every_minute(self):
        self.assertEqual(amount_basis([1.15, 2.2], [1.15, 2.2]), "exact")
        self.assertEqual(amount_basis([2, 0], [1.8, 0.2]), "cumulative_nearest_yuan")
        self.assertEqual(amount_basis([1, 1], [1.8, 0.2]), "cumulative_truncated_yuan")
        self.assertEqual(amount_basis([3, 0], [1.9, 1.1]), "different")

    def test_empty_open_can_differ_but_traded_prices_and_daily_counts_must_match(self):
        day, code = "2026-08-11", "000001.SZ"
        grid = session(day)
        zeros = [0, 0] + [100] * 238
        prices = [2.1, 2.1] + [2.0] * 238
        b = pd.DataFrame(
            dict(
                symbol=code,
                date=grid.strftime("%Y%m%d"),
                minute=grid.strftime("%H%M%S"),
                datetime=grid.strftime("%Y-%m-%d %H:%M:%S"),
                open=prices,
                high=prices,
                low=prices,
                close=prices,
                volume=zeros,
                amount=[2 * v for v in zeros],
                num_trades=[int(v > 0) for v in zeros],
            )
        )
        d = dict(open=2.0, high=2.0, low=2.0, close=2.0)
        original = dict(
            stock_code=code,
            security_id=code,
            raw={},
            leading=2,
            first_traded_at=str(grid[2]),
            daily_trade_count=238,
            trades=238,
            daily_ohlc=d,
            daily_amount=47600.0,
            amount=47600.0,
            daily_shares=23800.0,
        )
        minute = dict(
            time=grid.strftime("%Y-%m-%d %H:%M").tolist(),
            table={k: [2.0] * 240 for k in d} | {"volume": zeros, "amount": [2 * v for v in zeros]},
        )
        daily = dict(time=[day], table={k: [v] for k, v in (d | dict(volume=23800, amt=47600)).items()})
        count = dict(table={COUNT: [238]})
        ok = compare(day, original, b, minute, daily, count)
        self.assertEqual(ok["reasons"], [])
        self.assertEqual(ok["leading_display_differences"], 2)
        minute["table"]["open"][3] = 2.01
        count["table"][COUNT] = [239]
        bad = compare(day, original, b, minute, daily, count)
        self.assertEqual(bad["reasons"], ["traded_minute_prices", "daily_trades"])


if __name__ == "__main__":
    unittest.main()
