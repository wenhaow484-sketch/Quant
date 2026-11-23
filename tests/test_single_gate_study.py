import unittest

import numpy as np
import pandas as pd

from quant_core.single_gate_study import admission, comparison, measure


class SingleGateStudyTests(unittest.TestCase):
    def test_both_means_must_strictly_pass_without_absolute_value(self):
        table = pd.DataFrame({'factor': list('abcdef'), 'ic': [.03, .031, -.08, .05, .31, .04],
                              'rank_ic': [.2, .03, -.05, .04, .039, np.nan]})
        self.assertEqual(admission(table, .03), ['d', 'e'])

    def test_matched_pairs_and_signal_day_groups(self):
        x = np.array([1., 1., 2., 3., 4., 5., 6., 7., 8., 9., np.nan])
        y = np.array([2., 5., 1., 7., 3., 4., 8., 6., 0., np.nan, 50.])
        result = measure(x, y, 3)
        pairs = pd.DataFrame({'x': x, 'y': y}).dropna()
        self.assertAlmostEqual(result['ic'], pairs.corr().iloc[0, 1])
        self.assertAlmostEqual(result['rank_ic'], pairs.rank().corr().iloc[0, 1])
        self.assertAlmostEqual(result['rank_target_ic'], pairs.x.corr(pairs.y.rank()))
        self.assertAlmostEqual(result['top_spread'], 0 - pairs.y.mean())
        self.assertEqual((result['candidates'], result['valid'], result['pairs']), (11, 10, 9))
        self.assertTrue(np.isnan(measure(x, y, 10)['ic']))
        self.assertTrue(np.isnan(measure(np.ones(7), np.arange(7), 4)['rank_ic']))

    def test_compare_on_same_pool_even_if_future_return_missing(self):
        day = pd.DataFrame({'a': [1., 2., 9., 3.], 'b': [3., 2., np.nan, 1.], 'y20': [0., np.nan, 5., 1.]})
        both = comparison(day, ['b', 'a'])
        self.assertEqual(both.index.tolist(), [0, 1, 3])
        np.testing.assert_allclose(both.equal_rank, [2/3] * 3)
        self.assertEqual(both.best_single.tolist(), [3., 2., 1.])
