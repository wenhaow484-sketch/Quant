from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

folder = Path(__file__).resolve().parents[1] / "research" / "low_amount_roll_down"
with patch.object(sys, "path", [str(folder), *sys.path]):
    from auction_roll import Variant, select_orders
    from morning_roll import ReserveAccount, secondary_list
    from bounded_roll import Policy, StagedAccount
    from exit_capacity import sell_minutes
    from account import Position
from quant_core.research_stats import validate_economic_formula


def ranked():
    return pd.DataFrame({"security_id":list("abcdefgh"), "stock_code":["000001.SZ"]*8,
                         "trade_date":"2025-01-06", "close":10., "raw_rank":range(1,9), "pool_size":50,
                         "avg_amount_20d_cny":50_000_000.,
                         "avg_auction_20d_cny":[0,90_000,110_000,1_300_000,2_600_000,3_000_000,5_000_000,6_000_000]})


def morning():
    frame=ranked().set_index("security_id")
    return pd.DataFrame({"auction_price":10., "auction_amount_cny":frame.avg_auction_20d_cny,
                         "px0935":10.,"is_st":False,"limit_up":11., "vwap0937":10.,"shares0937":100_000.},index=frame.index)


def bar(*,volume=1_000_000.,price=10.,lo=9.):
    return SimpleNamespace(pre_close=10.,limit_up=11.,limit_down=lo,auction_price=price,
                           auction_volume_shares=volume,vwap0937=10.,shares0937=15_000.,high0937=10.02,
                           close=10.,mark_ok=True,is_st=False)


class LowAmountRollDownTests(unittest.TestCase):
    def test_size_thresholds_skip_infeasible_candidates_in_rank_order(self):
        cfg=SimpleNamespace(daily_cap_rate=.001,causal_auction_cap_rate=.01,buy_cap_multiple=1.03)
        pool=ranked()
        self.assertEqual(list(select_orders(pool,Variant("lot",0),cfg).security_id),list("cdef"))
        self.assertEqual(list(select_orders(pool,Variant("half",12_500),cfg).security_id),list("defg"))
        self.assertEqual(list(select_orders(pool,Variant("full"),cfg).security_id),list("efgh"))
        self.assertEqual(list(select_orders(pool,Variant("decile",decile=True),cfg).security_id),["e"])
        # A 200-share minimum still applies to STAR securities.
        pool.loc[pool.security_id.eq("c"),"stock_code"]="688001.SH"
        self.assertEqual(select_orders(pool,Variant("lot",0),cfg).security_id.iloc[0],"d")
        validate_economic_formula("-rolling_mean(amount_cny, 20)")

    def test_only_information_available_at_0935_changes_reserve_list(self):
        prior=ranked().set_index("security_id"); now=morning()
        expected=list(secondary_list(prior,now,"roll").index)
        self.assertEqual(expected,list("efgh"))
        altered=now.assign(vwap0937=99.,shares0937=0.,close=.01)
        self.assertEqual(list(secondary_list(prior,altered,"roll").index),expected)
        now.loc["e","auction_amount_cny"]=np.nan
        now.loc["f","px0935"]=11.
        now.loc["g","is_st"]=True
        self.assertEqual(list(secondary_list(prior,now,"roll").index),["h"])

    def test_four_slots_and_no_recycling_within_one_minute(self):
        prior=ranked().set_index("security_id"); now=morning()
        reserves=secondary_list(prior,now,"roll"); account=ReserveAccount("roll")
        # All opening orders fail. The fifth applicant cannot replace a failed order in the same bar.
        bars={s:bar(volume=0.) for s in prior.index}
        reserves=pd.concat([reserves,reserves.tail(1).rename(index={"h":"i"}).assign(raw_rank=9)])
        bars["i"]=bar()
        bars["g"].high0937=11.
        account.day("2025-01-07",1,bars,prior,reserves,False,False)
        self.assertEqual(set(account.positions),set("efh"))
        buys=[x for x in account.orders if x["round"]=="09:37" and x["status"] in ("partial","filled")]
        self.assertTrue(all(x["shares"]==100 and x["participation"]<=.01 for x in buys))
        self.assertGreater(account.cash,96_000.)
        self.assertAlmostEqual(account.cash,100000-sum(x["shares"]*x["price"]+x["fee"]+x["slippage"] for x in buys))
        account.day("2025-01-08",2,{s:bar(price=9.) for s in prior.index},prior,reserves,True,False)
        self.assertEqual(set(account.positions),set("efh"))
        account.day("2025-01-09",3,{s:bar() for s in prior.index},prior,reserves,True,True)
        self.assertFalse(account.positions)
        self.assertTrue(all(x["date"]>x["entry_day"] for x in account.orders if x["side"]=="sell"))

    def test_partial_auction_fill_is_never_reordered_in_second_round(self):
        prior=ranked().set_index("security_id"); now=morning()
        now.loc["d","auction_amount_cny"]=4_000_000.
        reserves=secondary_list(prior,now,"roll"); book=ReserveAccount("roll")
        bars={s:bar(volume=0.) for s in prior.index}
        bars["d"]=bar(volume=15_000.)
        book.day("2025-01-07",1,bars,prior,reserves,False,False)
        attempts=[x for x in book.orders if x["security_id"]=="d" and x["side"]=="buy"]
        self.assertEqual(len(attempts),1)
        self.assertEqual(attempts[0]["status"],"partial")
        self.assertEqual(len(book.positions),4)

    def test_daily_adds_reserve_cash_once_and_stop_at_the_slot_target(self):
        prior=ranked().set_index("security_id").iloc[3:7].copy()
        prior["avg_auction_20d_cny"]=20_000_000.
        book=StagedAccount(Policy("bounded",50))
        bars={sid:bar() for sid in prior.index}
        for seq in range(1,9):
            day=f"2025-03-{seq:02d}"
            before=book.cash
            plan=book.make_orders(prior)
            self.assertLessEqual(sum(o.shares*o.limit*1.004+5 for o in plan),before+1e-8)
            book.day(day,seq,prior,bars,False,False)
        self.assertEqual(set(book.positions),set(prior.index))
        self.assertTrue(all(20_000<=p.shares*p.last_mark<=25_000 for p in book.positions.values()))
        self.assertTrue(any(o.get("adding") for o in book.orders))
        self.assertEqual(book.make_orders(prior),[])
        for order in book.orders:
            if order["side"]=="buy":
                self.assertLessEqual(order["shares"]*order["price"],5_000)

    def test_a_locked_sale_does_not_release_its_cash_or_slot(self):
        prior=ranked().set_index("security_id").iloc[3:].copy()
        prior["avg_auction_20d_cny"]=20_000_000.
        book=StagedAccount(Policy("bounded",4))
        bars={sid:bar() for sid in prior.index}
        book.day("2025-01-07",1,prior,bars,False,False)
        excluded=prior.iloc[0].name
        next_day=prior.iloc[1:]
        bars[excluded]=bar(price=9.)
        book.day("2025-01-08",2,next_day,bars,False,False)
        self.assertIn(excluded,book.pending)
        self.assertNotIn(next_day.index[-1],book.positions)
        bars[excluded]=bar()
        book.day("2025-01-09",3,next_day,bars,False,False)
        self.assertNotIn(excluded,book.positions)
        self.assertNotIn(next_day.index[-1],book.positions)
        book.day("2025-01-10",4,next_day,bars,False,False)
        self.assertIn(next_day.index[-1],book.positions)

    def test_later_sell_window_uses_its_own_limit_and_quantity(self):
        b=StagedAccount(Policy("sample",50))
        b.positions["a"]=Position(300,0,"2025-01-06",10.,0)
        signal=SimpleNamespace(close=10.)
        liquid=SimpleNamespace(low=9.96,vwap=10.,volume_shares=15_000.)
        touches_limit=SimpleNamespace(low=9.90,vwap=10.,volume_shares=1_000_000.)
        tape={("a",575):signal,("a",577):liquid,("a",585):signal,("a",587):touches_limit,
              ("a",597):liquid}
        sell_minutes(b,"2025-01-07",{"a":bar()},tape)
        self.assertEqual(b.positions["a"].shares,200)
        self.assertEqual(len(b.orders),1)
        self.assertEqual(b.orders[0]["end_minute"],577)
        self.assertLessEqual(b.orders[0]["participation"],.01)
