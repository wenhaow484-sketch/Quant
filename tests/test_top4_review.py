from types import SimpleNamespace
import unittest

import numpy as np
import pandas as pd

from quant_core.ml_experiment import TARGET
from quant_core.top4_attribution import reconcile
from quant_core.top4_portfolio import INITIAL, simulate
from quant_core.top4_research import STATUS, STRATEGIES, rank_day


def bar(**changes):
    return SimpleNamespace(**({'stock_code': '000001.SZ', 'open': 10., 'open_post': 30.,
        'close_post': 30., 'is_st': False, 'is_suspended': False, 'identity_warning': False,
        'trade_status_native': '0', 'open_post_verified': True, 'limit_up': 11.,
        'limit_down': 9., 'volume_shares': 10_000_000.} | changes))


class Top4ReviewTests(unittest.TestCase):
    def setUp(self):
        self.days = pd.bdate_range('2025-01-02', periods=27)
        self.prior = pd.Timestamp('2024-12-31')
        self.signal = {self.prior: [(1, 'stable', '000001.SZ', 10.)]}
        self.bars = {day: {'stable': bar()} for day in self.days}

    def test_market_day_hold_suspension_and_identity_change(self):
        self.bars[self.days[20]]['stable'] = bar(is_suspended=True, close_post=1.)
        self.bars[self.days[21]]['stable'] = bar(stock_code='000002.SZ', open_post=36.)
        nav, orders, holdings = simulate(self.days, self.prior, self.bars, self.signal, 'xgb', 0, 'base', {})
        buy, blocked_sell, sell = list(orders.itertuples(index=False))
        self.assertEqual(buy.due_date, self.days[20])
        self.assertEqual(blocked_sell.status, 'suspended')
        self.assertEqual(sell.stock_code, '000002.SZ')
        self.assertEqual(sell.date, self.days[21])
        self.assertEqual(sell.signal_date, self.prior)
        self.assertEqual(blocked_sell.signal_date, self.prior)
        self.assertAlmostEqual(sell.gross, buy.gross * 1.2)
        self.assertAlmostEqual(nav.iloc[20].locked_value, buy.gross)
        self.assertTrue(holdings.iloc[-1].overdue)
        self.assertAlmostEqual(nav.equity.iloc[-1], INITIAL + buy.gross*.2 - nav.costs.sum())
        self.assertAlmostEqual(nav.same_fills_before_cost.iloc[-1], INITIAL + buy.gross*.2)
        original = orders.copy()
        original.loc[original.side.eq('sell'), 'signal_date'] = self.days[-1]
        lots, _, _, errors = reconcile(nav, original, holdings, {})
        self.assertAlmostEqual(lots.net_pnl.item(), nav.equity.iloc[-1] - INITIAL)
        self.assertEqual(errors['known_phase0_sale_signal_rows'], 2)

    def test_limits_and_unknown_do_not_create_cash_or_remove_holdings(self):
        self.bars[self.days[0]]['stable'] = bar(open=11.)
        nav, orders, _ = simulate(self.days, self.prior, self.bars, self.signal, 'xgb', 0, 'base', {})
        self.assertEqual(orders.iloc[0].status, 'at_or_near_up_limit')
        self.assertEqual(nav.equity.iloc[-1], INITIAL)
        self.bars[self.days[0]]['stable'] = bar()
        self.bars[self.days[20]]['stable'] = bar(open=9.)
        nav, orders, _ = simulate(self.days, self.prior, self.bars, self.signal, 'xgb', 0, 'base', {'stable': self.days[21]})
        self.assertEqual(orders.iloc[1].status, 'at_or_near_down_limit')
        self.assertEqual(orders.iloc[-1].status, 'confirmed_delisted_recovery_unknown')
        self.assertEqual(nav.positions.iloc[-1], 1)
        self.assertAlmostEqual(nav.stress_equity.iloc[-1], nav.cash.iloc[-1])

    def test_delayed_sale_cannot_fund_same_auction_or_free_its_slot(self):
        codes = ['000001.SZ', '000002.SZ', '000003.SZ', '000004.SZ']
        prior_picks = [(i, code, code, 10.) for i, code in enumerate(codes, 1)]
        days = pd.bdate_range('2025-01-02', periods=42)
        bars = {day: {code: bar(stock_code=code, is_suspended=index == 20) for code in codes}
                for index, day in enumerate(days)}
        signals = {self.prior: prior_picks, days[20]: prior_picks}
        nav, orders, _ = simulate(days, self.prior, bars, signals, 'xgb', 0, 'base', {})
        next_auction = orders.loc[orders.date.eq(days[21])]
        self.assertEqual(next_auction.loc[next_auction.side.eq('sell'), 'status'].tolist(), ['simulated']*4)
        self.assertEqual(next_auction.loc[next_auction.side.eq('buy'), 'status'].tolist(), ['already_held_at_order_time']*4)
        self.assertEqual(nav.iloc[21].positions, 0)

    def test_ranks_and_top4_do_not_condition_on_future_label(self):
        group = pd.DataFrame({
            'trade_date': self.prior, 'label_open_post_entry_date': self.days[0],
            'label_open_post_exit_date_20': self.days[20], 'stage': 'test',
            'stock_code': list('abcdef'), 'security_id': list('ABCDEF'),
            'mom_5': range(6), 'mom_10': range(6), 'mom_20': range(6), 'xgb': range(6),
            'observed': [True]*6, TARGET: np.arange(6)*.02, STATUS: 'valid',
        })
        ranks, _, top = rank_day(group)
        group.loc[5, [TARGET, 'observed']] = [np.nan, False]
        other, _, different = rank_day(group)
        for name in STRATEGIES:
            pd.testing.assert_series_equal(ranks[f'{name}_rank'], other[f'{name}_rank'])
        pd.testing.assert_series_equal(top.stock_code, different.stock_code)
        self.assertFalse(different.loc[(different.stock_code == 'f') & (different.strategy == 'xgb'), 'observed'].item())


if __name__ == '__main__':
    unittest.main()
