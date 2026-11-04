"""开盘回测契约的反事实、排序和账户测试。"""
import unittest
from types import SimpleNamespace
from dataclasses import replace
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np

import pandas as pd

from quant_core.top4_portfolio import simulate
from quant_core.backtest_contract import BacktestContract, comparison_contracts
from quant_core.top4_ranking import rank_candidates, tie_statistics


def bar(**changes):
    return SimpleNamespace(**(dict(stock_code='000001.SZ', open=10., open_post=30.,
        close=10., high=11., low=9., close_post=30., is_st=False, is_suspended=False,
        identity_warning=False, trade_status_native='0', open_post_verified=True,
        limit_up=11., limit_down=9., volume_shares=10_000_000., amount_cny=100_000_000.) | changes))


class OpeningTimingTests(unittest.TestCase):
    def setUp(self):
        self.days = pd.bdate_range('2025-01-02', periods=49)
        self.prior = pd.Timestamp('2024-12-31')
        self.signals = {self.prior: [(1, 'stable', '000001.SZ', 10.)], self.days[20]: [(1, 'stable', '000001.SZ', 10.)]}
        self.bars = {day: {'stable': bar()} for day in self.days}
        self.contract = comparison_contracts()['B']

    def run_path(self, contract=None, diagnostics=None, intents=None):
        return simulate(self.days, self.prior, self.bars, self.signals, 'xgb', 0, 'base', {},
                        contract=contract or self.contract, diagnostics=diagnostics, intents=intents)

    def test_final_volume_must_not_decide_opening_fill(self):
        first_diag, second_diag = [], []
        before = self.run_path(diagnostics=first_diag)
        for i, volume in ((0, 1.), (20, np.nan), (21, 0.)):
            self.bars[self.days[i]]['stable'] = bar(volume_shares=volume)
        after = self.run_path(diagnostics=second_diag)
        for left, right in zip(before, after):
            pd.testing.assert_frame_equal(left, right)
        self.assertFalse(any(x['would_legacy_volume_reject'] for x in first_diag))
        self.assertTrue(any(x['volume_decisive_given_other_checks'] for x in second_diag))
        legacy = self.run_path(comparison_contracts()['A'])
        self.assertEqual(legacy[1].iloc[0].status, 'daily_volume_sanity_veto')
        self.assertNotEqual(legacy[0].equity.iloc[-1], after[0].equity.iloc[-1])

    def test_same_day_high_low_close_only_affects_end_of_day_mark(self):
        before = self.run_path()
        self.bars[self.days[0]]['stable'] = bar(high=100., low=1., close=80., close_post=240., amount_cny=1.)
        after = self.run_path()
        pd.testing.assert_frame_equal(before[1], after[1])
        self.assertNotEqual(before[0].equity.iloc[0], after[0].equity.iloc[0])

    def test_later_data_does_not_change_earlier_trades(self):
        before = self.run_path()
        for day in self.days[22:]:
            self.bars[day]['stable'] = bar(open=9.5, open_post=28.5, close_post=1., volume_shares=1.)
        after = self.run_path()
        for left, right in zip(before, after):
            pd.testing.assert_frame_equal(left.loc[left.date < self.days[22]], right.loc[right.date < self.days[22]])

    def test_opening_quote_changes_fill_price_not_prepared_buy_quantity(self):
        original_intents, changed_intents = [], []
        before = self.run_path(intents=original_intents)[1].iloc[0]
        self.bars[self.days[0]]['stable'] = bar(open=10.1, open_post=30.3)
        after = self.run_path(intents=changed_intents)[1].iloc[0]
        self.assertEqual(original_intents[0], changed_intents[0])
        self.assertEqual(before.units, after.units)
        self.assertEqual(before.buy_cap, after.buy_cap)
        self.assertEqual(before.signal_date, after.signal_date)
        self.assertNotEqual(before.gross, after.gross)

    def test_sell_intention_precedes_quote_equivalent_unit_diagnostic(self):
        self.signals = {self.prior:self.signals[self.prior]}
        before,after=[],[]
        self.run_path(intents=before)
        self.bars[self.days[20]]['stable'] = bar(open=10.1,open_post=31.)
        self.run_path(intents=after)
        self.assertEqual(before,after)
        self.assertEqual(before[1]['exit_fraction'],1.)
        self.assertIsNone(before[1]['order_units'])

    def test_hold_and_rebalance_are_independent(self):
        self.signals[self.days[6]] = [(1, 'stable', '000001.SZ', 10.)]
        cfg = replace(self.contract, hold_market_days=2, rebalance_interval=7)
        nav, orders, holdings = self.run_path(cfg)
        self.assertEqual(orders.loc[orders.side.eq('buy'), 'date'].tolist(), [self.days[0], self.days[7], self.days[21]])
        self.assertEqual(orders.iloc[1].date, self.days[2])
        self.assertEqual(cfg.label_horizon, 20)

    def test_legacy_defaults_and_explicit_legacy_match(self):
        default = simulate(self.days, self.prior, self.bars, self.signals, 'xgb', 0, 'base', {})
        explicit = self.run_path(comparison_contracts()['A'])
        for a, b in zip(default, explicit):
            pd.testing.assert_frame_equal(a, b)

    def test_failed_sale_does_not_fund_buys_or_delete_locked_position(self):
        for day in self.days[20:]:
            self.bars[day]['stable'] = bar(is_suspended=True, close_post=1.)
        nav, orders, holdings = self.run_path()
        self.assertEqual(nav.positions.iloc[-1], 1)
        self.assertEqual(nav.cash.iloc[-1], nav.cash.iloc[0])
        self.assertEqual(nav.locked_value.iloc[-1], orders.iloc[0].gross)
        self.assertTrue(holdings.iloc[-1].overdue)

    def test_economic_return_has_no_extra_dividend_and_cash_reconciles(self):
        self.signals = {self.prior: self.signals[self.prior]}
        self.bars[self.days[20]]['stable'] = bar(open=5., open_post=36., limit_down=4.)
        nav, orders, holdings = self.run_path()
        buy, sell = list(orders.itertuples(index=False))
        self.assertAlmostEqual(sell.gross, buy.gross * 36. / 30.)
        self.assertAlmostEqual(nav.equity.iloc[-1], self.contract.initial_cash + buy.gross*.2 - orders.fee.sum() - orders.slippage.sum())
        marks = holdings.groupby('date').value.sum().reindex(nav.date, fill_value=0).to_numpy()
        np.testing.assert_allclose(nav.cash+marks, nav.equity, rtol=0, atol=1e-8)

    def test_unsupported_configuration_rejected(self):
        for patch in (dict(reuse_sale_proceeds=True), dict(refill_failed_buys=True), dict(weight_policy='equal_nav'),
                      dict(phase=21), dict(max_positions=True), dict(execution='base'), dict(volume_policy='ignore_all'),
                      dict(initial_cash=float('nan')), dict(hold_market_days=1.5)):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                replace(self.contract, **patch)

    def test_contract_record_requires_all_nested_execution_fields(self):
        self.assertEqual(BacktestContract.from_record(self.contract.record()), self.contract)
        for name in ('liquidity', 'limit_buffer'):
            record = self.contract.record()
            del record['execution'][name]
            with self.subTest(missing=name), self.assertRaises(ValueError):
                BacktestContract.from_record(record)


class TieRankingTests(unittest.TestCase):
    def setUp(self):
        self.frame = pd.DataFrame(dict(trade_date=pd.Timestamp('2025-01-02'), security_id=list('abcdefghi'),
            stock_code=[f'{i:06}.SZ' for i in range(1, 10)], xgb=[2.]+[1.]*7+[.5], mom_20=[-2.]+[-1.]*7+[-.5],
            future_label=np.arange(9), observed=True))
        self.contract = comparison_contracts()['C']

    def test_exact_boundary_ties_shuffle_and_future_labels(self):
        one = rank_candidates(self.frame, 'xgb', self.contract)
        changed = self.frame.sample(frac=1, random_state=7)
        changed['future_label'] = np.nan
        changed['observed'] = False
        other = rank_candidates(changed, 'xgb', self.contract)
        self.assertEqual(one.security_id.tolist(), other.security_id.tolist())
        stats = tie_statistics(one, 4)
        self.assertEqual(stats['boundary_tie_size'], 7)
        self.assertTrue(stats['boundary_tie_crosses'])
        self.assertEqual(stats['boundary_slots'], 3)

    def test_effective_symbol_change_preserves_identity_selection(self):
        before = rank_candidates(self.frame, 'xgb', self.contract).security_id.tolist()
        self.frame['stock_code'] = list(reversed(self.frame.stock_code.tolist()))
        self.assertEqual(before, rank_candidates(self.frame, 'xgb', self.contract).security_id.tolist())

    def test_non_tied_score_order_and_near_ties_are_not_rounded(self):
        self.frame['xgb'] = [1.+i*1e-10 for i in range(9)]
        hashed = rank_candidates(self.frame, 'xgb', self.contract)
        legacy = rank_candidates(self.frame, 'xgb', comparison_contracts()['A'])
        self.assertEqual(hashed.security_id.tolist(), legacy.security_id.tolist())
        self.assertFalse(tie_statistics(hashed, 4)['boundary_tie_crosses'])
        self.assertGreater(tie_statistics(hashed, 4)['near_distinct_boundary_count'], 0)

    def test_cross_process_hash_is_stable(self):
        code = ("import pandas as pd; from quant_core.top4_ranking import rank_candidates; "
                "from quant_core.backtest_contract import comparison_contracts; "
                "f=pd.DataFrame(dict(trade_date='2025-01-02',security_id=list('abcdef'),stock_code=list('ABCDEF'),xgb=1.)); "
                "print(rank_candidates(f,'xgb',comparison_contracts()['C']).head(4).security_id.tolist())")
        source = str(Path(__file__).resolve().parents[1] / 'src')
        environment = dict(os.environ, PYTHONPATH=os.pathsep.join([source, *sys.path]))
        values = [subprocess.check_output([sys.executable, '-c', code], text=True,
                  env=dict(environment, PYTHONHASHSEED=str(seed))) for seed in (1, 42)]
        self.assertEqual(*values)

    def test_old_top4_is_not_the_new_candidate_pool(self):
        ordered = rank_candidates(self.frame, 'xgb', self.contract)
        old = rank_candidates(self.frame, 'xgb', comparison_contracts()['A']).head(4)
        self.assertTrue(set(ordered.head(4).security_id)-set(old.security_id))


if __name__ == '__main__':
    unittest.main()
