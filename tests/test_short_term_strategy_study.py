from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

folder = Path(__file__).resolve().parents[1] / "research" / "short_term_strategies"
with patch.object(sys, "path", [str(folder), *sys.path]):
    from account import Account, Position
    from signals import ARMS, RULES, Intent, daily_plans, features
    from timing import EventBook, paired


def bar(**changes):
    values = dict(pre_close=10., limit_up=11., limit_down=9., auction_price=10.,
                  auction_volume_shares=1_000_000., is_st=False, close=10., mark_ok=True,
                  vwap0937=10., high0937=10.01, shares0937=50_000.,
                  vwap1447=10., high1447=10.01, shares1447=50_000.)
    return SimpleNamespace(**(values | changes))


def order(stock="a"):
    return Intent(stock, 10., 60_000_000., 2_000_000.)


class ShortTermStrategyTests(unittest.TestCase):
    def test_future_sale_cash_cannot_fund_a_buy_in_the_same_auction(self):
        account = Account(RULES[0], audit=True)
        account.cash = 0.
        account.positions["old"] = Position(10_000, 10, "2025-05-08", 10., 9)
        account.step("2025-05-12", 10, {"old": bar(), "a": bar()}, [order()])
        self.assertGreater(account.cash, 99_000)
        self.assertEqual(account.positions, {})
        self.assertEqual(account.orders[-1]["budget"], 0.)

    def test_post_signal_bar_capacity_blocked_exits_and_terminal_stress(self):
        account = Account(RULES[4], audit=True)
        account.step("2025-05-12", 10, {"a": bar()}, [order()])
        self.assertEqual(account.positions["a"].shares, 500)
        self.assertEqual(account.orders[0]["participation"], .01)
        self.assertEqual(account.positions["a"].due, 11)
        account.step("2025-05-13", 11, {"a": bar(auction_price=9., close=9.)}, [])
        self.assertEqual(account.positions["a"].shares, 500)
        self.assertEqual(account.nav[-1]["remaining_on_exit"], 1)
        account.step("2025-05-14", 12, {"a": bar(pre_close=9., auction_price=9.5,
                     auction_volume_shares=20_000., limit_down=8.1, close=9.5)}, [], terminal=True)
        self.assertEqual(account.positions["a"].shares, 300)
        self.assertAlmostEqual(account.nav[-1]["terminal_inventory"], 2850.)
        self.assertAlmostEqual(account.nav[-1]["equity"], account.cash)

    def test_straddling_limit_or_equality_gives_no_fill(self):
        for high in (10.10, 10.11):
            account = Account(RULES[4], audit=True)
            account.step("2025-05-12", 10, {"a": bar(high0937=high)}, [order()])
            self.assertFalse(account.positions)
            self.assertEqual(account.orders[0]["status"], "limit_not_crossed")
        account = Account(RULES[3], audit=True)
        account.step("2025-05-12", 10, {"a": bar(auction_price=9.85)}, [order()])
        self.assertEqual(account.orders[0]["status"], "limit_not_crossed")

    def test_missing_sessions_or_unproved_adjustment_seam_invalidate_a_breakout(self):
        x = pd.DataFrame(dict(session=np.arange(82), security_id="600001.SH", stock_code="600001.SH",
                         trade_date=pd.bdate_range("2025-01-02", periods=82).strftime("%Y-%m-%d"),
                         units_verified=True, identity_warning=False, is_suspended=False, is_st=False,
                         entry_candidate=True, trade_status_native="0", close=10., open=10.,
                         close_post=10., amount_cny=60_000_000., auction_amount_cny=2_000_000.,
                         size=22., post_chain="history"))
        x.loc[81, ["close", "close_post", "amount_cny"]] = [10.5, 10.5, 120_000_000.]
        def last(frame):
            return features(frame, 81, {"600001.SH": 0}).iloc[0]
        self.assertAlmostEqual(last(x).breakout, .05)
        self.assertTrue(last(x).eligible)
        self.assertTrue(np.isnan(last(x.drop(70)).breakout))
        x.loc[81, "post_chain"] = "new"
        self.assertTrue(np.isnan(last(x).breakout))

    def test_same_day_outcomes_do_not_change_plans(self):
        ix = pd.Index([f"{600000+i}.SH" for i in range(300)], name="security_id")
        seq = np.arange(len(ix))
        prev = pd.DataFrame(dict(eligible=True, size=20+seq/300., avg_amount_20d_cny=65e6+seq*2e4,
                                 avg_auction=2e6, close=10., washout=seq, pullback=seq, breakout=seq,
                                 discount=seq), index=ix)
        today = pd.DataFrame(dict(is_st=False, identity_warning=False, pre_close=10., px0931=9.5,
                                  px0935=9.9, px1400=9.7, px1445=9.9, close=14., shares1447=0.), index=ix)
        base = daily_plans(prev, today, 20, True)
        revised = daily_plans(prev, today.assign(close=1., shares1447=50000., auction_volume_shares=1.),
                              20, True)
        self.assertEqual(base, revised)
        for arm in ARMS[1:]:
            ids = lambda a: {i.sid for i in base["washout"][a]}
            self.assertEqual(len(ids(arm)), 3)
            self.assertFalse(ids(arm) & ids("strategy"))

    def test_four_session_event_stays_in_cash_until_trigger_and_matches_cash_flow(self):
        book = EventBook(False)
        book.advance("2025-05-09", 9, {}, None, [], False)
        self.assertEqual(book.equity, 100_000)
        book.advance("2025-05-12", 10, {"a":bar()}, "2025-05-12", [order()], False)
        self.assertTrue(book.positions)
        for seq, day in ((11,"2025-05-13"),(12,"2025-05-14"),(13,"2025-05-15")):
            book.advance(day, seq, {"a":bar()}, None, [], False)
            self.assertTrue(book.positions)
        book.advance("2025-05-16", 14, {"a":bar(auction_price=10.5)}, None, [], True)
        self.assertFalse(book.positions)
        self.assertEqual(len(book.events), 1)
        self.assertAlmostEqual(book.events[0]["ret"], book.cash/100_000-1)

    def test_delayed_comparisons_pair_by_original_event_and_preserve_missingness(self):
        events = [dict(origin=day, delay=d, ret=val if d else .04)
                  for day in ("a","b","c","d") for d,val in ((0,0), (5,.01), (10,.02), (15,.03))]
        events[-1]["ret"] = np.nan
        stats = paired(list(reversed(events)))
        self.assertEqual((stats["events"],stats["paired"]), (4,3))
        self.assertAlmostEqual(stats["timing_premium"],.02)
