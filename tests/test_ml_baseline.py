import unittest

import numpy as np
import pandas as pd

from quant_core.ml_experiment import BOUNDARIES, MATURITY, TARGET, classify, evaluate_day
from quant_core.ml_mart import HORIZONS, audit_month


class BaselineTests(unittest.TestCase):
    def test_split_uses_entry_and_strict_maturity_cutoff(self):
        boundaries = pd.DatetimeIndex(BOUNDARIES, tz='Asia/Shanghai')
        decisions = pd.DatetimeIndex(['2023-12-28', '2023-12-28', '2024-01-02', '2024-01-02'], tz='Asia/Shanghai')
        frame = pd.DataFrame({'earliest_decision_at': decisions, 'feature_available_at': decisions - pd.Timedelta(days=1),
            MATURITY: pd.DatetimeIndex(['2023-12-31', '2024-01-01', '2024-02-01', None], tz='Asia/Shanghai'),
            TARGET: [.02, .03, .04, np.nan], 'label_open_post_valid_20': [True, True, True, False],
            'entry_candidate': True, 'features_valid': True})
        stage, score, observed, reason = classify(frame, boundaries)
        self.assertEqual(stage.tolist(), ['train', 'train', 'validation', 'validation'])
        self.assertTrue(score.all())
        self.assertEqual(observed.tolist(), [True, False, True, False])
        self.assertEqual(reason.tolist(), ['supervised', 'immature_at_cutoff', 'supervised', 'label_missing'])

    def test_top4_and_groups_are_fixed_before_label_filter(self):
        frame = pd.DataFrame({'stock_code': [f'{i:06d}.SZ' for i in range(10)], 'xgb': np.arange(10.),
            'momentum': np.arange(10.), 'mom_20': np.arange(10.), 'observed': [True] * 9 + [False],
            TARGET: [*np.arange(9.) / 10, np.nan]})
        result = evaluate_day(frame)
        self.assertEqual(result['xgb_top4_selected'], 4)
        self.assertEqual(result['xgb_top4_observed'], 3)
        self.assertEqual(result['xgb_q1_selected'], 2)
        self.assertEqual(result['xgb_q1_return'], .8)

    def test_market_offsets_and_origin_state_guard(self):
        days = pd.bdate_range('2025-01-01', periods=30).delete(3)
        tz = 'Asia/Shanghai'
        frame = pd.DataFrame({'stock_code': ['000001.SZ'], 'trade_date': [days[0]],
            'historical_entry_candidate': [True], 'entry_candidate': [True], 'features_valid': [True],
            'identity_warning': [False], 'is_st': pd.Series([False], dtype='boolean'), 'is_suspended': [False],
            'research_ready': [False], 'mom_5': [0.], 'mom_10': [0.], 'mom_20': [0.],
            'feature_available_at': [(days[0] + pd.Timedelta(hours=15, minutes=1)).tz_localize(tz)],
            'earliest_decision_at': [(days[1] + pd.Timedelta(hours=9, minutes=30)).tz_localize(tz)],
            'label_open_post_entry_date': [days[1]]})
        for h in HORIZONS:
            frame[f'label_open_post_exit_date_{h}'] = days[h + 1]
            frame[f'label_open_post_available_at_{h}'] = (days[h + 1] + pd.Timedelta(hours=15, minutes=1)).tz_localize(tz)
            frame[f'label_open_post_valid_{h}'] = True
            frame[f'label_open_post_{h}'] = 0.
        audit_month(frame, days)
        frame['label_open_post_exit_date_20'] = days[20]
        with self.assertRaises(AssertionError):
            audit_month(frame, days)
        frame['label_open_post_exit_date_20'] = days[21]
        frame['is_st'] = pd.Series([pd.NA], dtype='boolean')
        with self.assertRaisesRegex(ValueError, '入场资格'):
            audit_month(frame, days)
