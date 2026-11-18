"""Leakage, backward compatibility and financial boundary checks on synthetic data."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from quant_core.cross_section import transform_features, transform_target
from quant_core.lab_benchmark import relative_statistics
from quant_core.lab_diagnostics import evaluate_day, quote_paths, target_turnover
from quant_core.lab_runner import training_key
from quant_core.lab_spec import LEGACY_OPTIONS, defaults, fee_calendar, resolved, variants
from quant_core.lab_training import train
from quant_core.lab_account import normalize_ledger


class ResearchMethodTests(unittest.TestCase):
    def test_mixed_blocked_and_filled_orders_keep_missing_amounts_and_numeric_flows(self):
        frame = pd.DataFrame(dict(phase=[0,0,1], status=['blocked','simulated','blocked'],
                                  gross=pd.Series([None,100.,None],dtype=object), fee=[None,5.,None]))
        normalize_ledger(frame, {'gross':'float64','fee':'float64'})
        self.assertEqual(frame.gross.dtype, np.dtype('float64'))
        self.assertTrue(frame.loc[frame.status.eq('blocked'),'gross'].isna().all())
        fills=frame.loc[frame.status.eq('simulated')].copy()
        fills['flow']=fills.gross-fills.fee
        self.assertEqual(fills.groupby('phase').flow.cumsum().tolist(), [95.])
        with self.assertRaises(ValueError):
            normalize_ledger(pd.DataFrame({'gross':['not a number']}), {'gross':'float64'})

    def test_cross_sections_preserve_missing_candidates_ties_and_dates(self):
        frame = pd.DataFrame(dict(trade_date=pd.to_datetime(['2024-01-02']*5 + ['2024-01-03']*3),
                                  factor=[-10., 0., 0., 1000., np.nan, 7., 7., np.nan]), index=[8,3,7,1,9,4,6,5])
        result, names = transform_features(frame, ['factor'], 'mad_rank', 3., True)
        self.assertEqual(result.index.tolist(), frame.index.tolist())
        np.testing.assert_allclose(result.factor.iloc[:4], [.125, .5, .5, .875])
        np.testing.assert_allclose(result.factor.iloc[5:7], [.5, .5])
        self.assertTrue(result.factor.isna().equals(frame.factor.isna()))
        self.assertEqual(names, ['factor', 'factor__missing'])
        self.assertEqual(result.factor__missing.tolist(), [0,0,0,0,1,0,0,1])
        changed = frame.assign(target=np.arange(8)[::-1])
        pd.testing.assert_series_equal(result.factor, transform_features(changed, ['factor'], 'mad_rank', 3.)[0].factor)
        future = frame.copy()
        future.loc[future.trade_date.eq('2024-01-03'), 'factor'] = 1e6
        pd.testing.assert_series_equal(result.factor.iloc[:5], transform_features(future, ['factor'], 'mad_rank', 3.)[0].factor.iloc[:5])

    def test_zscore_winsorization_and_zero_mad(self):
        frame = pd.DataFrame(dict(trade_date=pd.Timestamp('2024-01-02'), factor=[1.,2.,3.,4.,1000.,np.nan]))
        result, _ = transform_features(frame, ['factor'], 'mad_zscore', 3.)
        clipped = np.array([1.,2.,3.,4.,3.+3.*1.4826])
        np.testing.assert_allclose(result.factor.iloc[:5], (clipped-clipped.mean())/clipped.std())
        constant = frame.assign(factor=1.)
        self.assertTrue(transform_features(constant, ['factor'], 'mad_zscore')[0].factor.eq(0.).all())
        with self.assertRaises(ValueError):
            transform_features(frame.assign(factor=np.inf), ['factor'])

    def test_fit_labels_are_transformed_only_after_maturity_purge(self):
        days = pd.bdate_range('2024-01-02', '2024-04-05')
        rows = []
        for day, decision in zip(days[:-1], days[1:]):
            for security, target in [('a', -.2), ('b', .2), ('c', 100.)]:
                rows.append(dict(trade_date=day, decision=decision, maturity=decision+pd.offsets.BDay(5),
                                 security_id=security, stock_code=security, target=target, mom_5=1.))
        frame = pd.DataFrame(rows)
        frame.loc[frame.security_id.eq('c'), 'maturity'] = pd.Timestamp('2025-01-01')
        spec = defaults() | dict(mode='train', train='2024-01-02', validation='2024-02-01',
                                evaluation='2024-03-01', end='2024-04-05', factors=['mom_5'], horizon=5)
        fitted, predictions = [], []
        def fit(config, x, y, folder):
            fitted.extend(y)
            return lambda matrix: np.zeros(len(matrix)), folder/'model'
        def save(settings, folder, name, data):
            if name.startswith('predictions_'):
                predictions.extend(data.security_id)
            return {}
        with TemporaryDirectory() as temporary, patch('quant_core.lab_training.samples', return_value=(frame,[])), \
                patch('quant_core.lab_training.fit', side_effect=fit), \
                patch('quant_core.lab_training.file_reference', return_value={}), \
                patch('quant_core.lab_training.save_frame', side_effect=save):
            train(SimpleNamespace(calendar=days, settings=None), spec, Path(temporary), lambda text: None)
        self.assertEqual(set(fitted), {.25,.75})
        self.assertIn('c', predictions)
        mature = frame.loc[frame.security_id.ne('c')]
        self.assertTrue(transform_target(mature, 'demean').groupby(mature.trade_date).mean().eq(0.).all())

    def test_old_specs_preserve_raw_top4_custom_fees_and_model_keys(self):
        old = {key:value for key,value in defaults().items() if key not in LEGACY_OPTIONS}
        old['positions'] = 4
        replay = variants(old)[0]
        self.assertEqual(replay['positions'], 4)
        self.assertEqual(replay['feature_transform'], 'raw')
        self.assertEqual(replay['target_transform'], 'raw')
        self.assertEqual(replay['stamp_policy'], 'custom')
        self.assertEqual(replay['benchmark'], 'none')
        spec = defaults() | dict(mode='train')
        for option, value in [('feature_transform','raw'), ('target_transform','raw'), ('missing_flags',True)]:
            self.assertNotEqual(training_key(spec), training_key(spec | {option:value}))
        self.assertEqual(training_key(spec), training_key(spec | {'positions':100}))
        self.assertEqual(defaults()['positions'], 50)
        with self.assertRaises(ValueError):
            variants(spec | dict(sweep='stamp', values=[.001, .0005]))

    def test_stamp_tax_follows_actual_fill_day_and_old_custom_rates(self):
        days = pd.bdate_range('2023-08-25', '2023-08-30')
        spec = defaults() | dict(start='2023-08-25', stop='2023-08-30')
        rate = fee_calendar(spec, days)
        self.assertEqual(rate(days[0]).stamp, .001)
        self.assertEqual(rate(days[1]).stamp, .0005)
        self.assertEqual(rate(days[1]).fee(10000., True)-rate(days[1]).fee(10000., False), 5.)
        self.assertEqual(fee_calendar(spec | {'stamp_policy':'custom','fees':spec['fees']|{'stamp':.003}}, days)(days[0]).stamp, .003)
        with self.assertRaises(ValueError):
            rate(pd.Timestamp('2008-09-18'))

    def test_factor_groups_turnover_and_coverage_do_not_follow_future_labels(self):
        frame = pd.DataFrame(dict(trade_date=pd.Timestamp('2024-01-02'), security_id=[str(i) for i in range(40)],
                                  factor=np.arange(40.), target=np.arange(40.)/100, observed=True))
        previous = {}
        daily, groups, _ = evaluate_day(frame, ['factor'], 5, previous)
        self.assertAlmostEqual(daily[0]['rank_ic'], 1.)
        self.assertEqual(groups[0]['selected'], 8)
        frame.loc[frame.factor.ge(32), 'observed'] = False
        _, changed, _ = evaluate_day(frame, ['factor'], 5, previous)
        self.assertEqual(changed[0]['selected'], 8)
        self.assertEqual(changed[0]['observed'], 0)
        self.assertEqual(changed[0]['target_turnover'], 0.)
        self.assertEqual(target_turnover({'a':1.}, {'b':1.}), 1.)
        self.assertEqual(target_turnover({'a':1.}, {}), 1.)

    def test_quote_paths_do_not_compound_overlapping_returns_or_skip_missing_legs(self):
        calendar = pd.bdate_range('2024-01-02', periods=6)
        groups = pd.DataFrame(dict(trade_date=calendar, stage='diagnostic', horizon=2, factor_id='factor',
                                   quantile=1, quote_return=.1, complete_labels=[True,True,False,True,True,True]))
        clipped = quote_paths(groups, calendar)
        self.assertTrue(clipped.loc[clipped.realization_date.isna(),'quote_nav'].isna().all())
        paths = quote_paths(groups, pd.bdate_range(calendar[0],periods=9))
        phase0 = paths.loc[paths.phase.eq(0), 'quote_nav']
        self.assertAlmostEqual(phase0.iloc[0], 1.1)
        self.assertTrue(phase0.iloc[1:].isna().all())
        np.testing.assert_allclose(paths.loc[paths.phase.eq(1),'quote_nav'], [1.1,1.21,1.331])

    def test_excess_includes_first_intraday_return_and_aligns_year_boundaries(self):
        days = pd.to_datetime(['2023-12-29', '2024-01-02', '2024-01-03'])
        curve, summary = relative_statistics(days, [1.1,1.21,1.2], [1.05,1.1,1.1])
        np.testing.assert_allclose(curve.relative_nav, np.array([1.1,1.21,1.2])/np.array([1.05,1.1,1.1]))
        annual = summary.set_index('period')
        self.assertAlmostEqual(annual.loc['2023','strategy_return'], .1)
        self.assertAlmostEqual(annual.loc['2024','strategy_return'], 1.2/1.1-1)
        self.assertAlmostEqual(annual.loc['all','return_difference'], .1)
        _, identical = relative_statistics(days, [1.,1.1,1.2], [1.,1.1,1.2])
        self.assertEqual(identical.tracking_error.iloc[0], 0.)
        self.assertTrue(np.isnan(identical.information_ratio.iloc[0]))
        with self.assertRaises(ValueError):
            relative_statistics(days, [1.,1.], [1.,1.,1.])


if __name__ == '__main__':
    unittest.main()
