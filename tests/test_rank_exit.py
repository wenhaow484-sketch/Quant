import unittest
from types import SimpleNamespace

import pandas as pd

from quant_core.backtest_contract import SCENARIOS
from quant_core.rank_exit import RankAccount, reconcile, reentries


def market(ranks, suspended=()):
    return {sid:SimpleNamespace(stock_code=sid,rank=rank,open=10.,close=10.,open_post=10.,close_post=10.,
                limit_up=11.,limit_down=9.,is_suspended=sid in suspended,is_st=False,identity_warning=False,
                trade_status_native='0',open_post_verified=True,post_chain='same',volume_shares=1000000.)
            for sid,rank in ranks}


class RankExitTests(unittest.TestCase):
    def test_block_entries_by_execution_month_and_keep_rank_exits(self):
        fee = SCENARIOS['base']
        for dates in [('2023-12-28','2023-12-29','2024-01-02','2024-01-03','2024-01-31','2024-02-01'),
                      ('2024-03-28','2024-03-29','2024-04-01','2024-04-02','2024-04-30','2024-05-06')]:
            signal, last, first, second, end, resume = pd.to_datetime(dates)
            book = RankAccount(4, no_entry_months=(1,4))
            original = market(zip('ABCD',range(1,5)))
            changed = market(zip('EBCDA',range(1,6)))
            book.step(last,signal,original,list('ABCD'),changed,{},fee)
            book.step(first,last,changed,list('EBCD'),changed,{},fee)
            book.step(second,first,changed,list('EBCD'),changed,{},fee)
            book.step(end,second,changed,list('EBCD'),changed,{},fee)
            self.assertEqual(set(book.holdings),set('BCD'))
            restricted = [o for o in book.orders if o['date'].month in (1,4)]
            self.assertEqual([(o['side'],o['security_id']) for o in restricted],[('sell','A')])
            book.step(resume,end,changed,list('EBCD'),changed,{},fee)
            self.assertEqual(set(book.holdings),set('EBCD'))

    def test_close_rank_and_cash_slots(self):
        days = pd.bdate_range('2023-01-02',periods=5)
        top = list('ABCD')
        changed = list('ABCE')
        first = market(zip(top,range(1,5)))
        second = market(zip(changed+['D'],range(1,6)))
        for keep in (4,5):
            book = RankAccount(keep)
            fee = SCENARIOS['base']
            book.step(days[1],days[0],first,top,second,{},fee)
            book.step(days[2],days[1],second,changed,market(zip('ABCED',range(1,6)),'D'),{},fee)
            self.assertEqual(set(book.holdings),set(top))
            book.step(days[3],days[2],second,changed,second,{},fee)
            if keep==4:
                self.assertEqual(set(book.holdings),set('ABC'))
                self.assertEqual([o['status'] for o in book.orders if o['side']=='sell'],['suspended','simulated'])
            else:
                self.assertEqual(set(book.holdings),set(top))
            book.step(days[4],days[3],second,changed,second,{},fee)
            self.assertEqual(set(book.holdings),set(changed if keep==4 else top))
            reconcile(pd.DataFrame(book.nav),pd.DataFrame(book.orders),pd.DataFrame(book.positions),book.initial,4)

    def test_reentry_counts_sessions_and_only_filled_orders(self):
        days = pd.bdate_range('2024-01-03',periods=9)
        rows = [dict(date=days[i],security_id='A',stock_code='A',side=side,status=status,rank=5,fee=2.,slippage=1.)
                for i,side,status in [(0,'sell','simulated'),(1,'buy','suspended'),(5,'buy','simulated'),
                                      (7,'sell','simulated')]]
        ev = reentries(pd.DataFrame(rows),days)
        self.assertEqual(list(ev.quick),[True,False])
        self.assertEqual(list(ev.full_window),[True,False])
        self.assertEqual(ev.iloc[0].pair_cost,6.)
