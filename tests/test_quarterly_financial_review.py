import unittest

import pandas as pd

from quant_core.accrual_experiment import FACTOR, attach_accrual
from quant_core.quarterly_filing_review import sample_quarter


class FilingSampleTests(unittest.TestCase):
    def setUp(self):
        self.design = dict(first='2026q2', seed='fixed', per_direction=4)
        self.info = pd.DataFrame([
            dict(security_id=str(i), stock_code=f'{i}.SZ', industry='unknown', board='main',
                 stratum=str(i%2), first_observed='2020-01-03', last_observed='2026-09-30')
            for i in range(12)])
        self.days = pd.DataFrame([
            dict(security_id=str(i), symbol=f'{i}.SZ', announced_on=pd.Timestamp(day))
            for i in range(7) for day in ('2026-07-01','2026-08-03')])

    def test_disjoint_frames_and_reproducible_rows(self):
        expected = sample_quarter(self.info, self.days, '2026q2', '2026-10-10', self.design)
        replay = sample_quarter(self.info.iloc[::-1], self.days.iloc[::-1], '2026q2', '2026-10-10', self.design)
        pd.testing.assert_frame_equal(expected, replay)
        self.assertEqual(expected.groupby('arm').size().to_dict(), {'forward':4,'reverse':4})
        self.assertTrue(expected.package_id.is_unique)
        self.assertEqual(expected.groupby('arm').weight.sum().to_dict(), {'forward':7., 'reverse':12.})
        self.assertTrue(expected.loc[expected.arm.eq('forward'),'conditional_day_probability'].eq(.5).all())

    def test_incomplete_disclosure_window_or_small_frame(self):
        for cutoff, quota in [('2026-09-29',4), ('2026-10-10',8)]:
            with self.assertRaises(ValueError):
                sample_quarter(self.info, self.days, '2026q2', cutoff, self.design | {'per_direction':quota})


class AccrualTests(unittest.TestCase):
    def setUp(self):
        self.frame = pd.DataFrame(dict(security_id=['one','two'], stock_code=['1.SZ','2.SZ'],
            trade_date=pd.to_datetime(['2023-10-10']*2), decision=pd.to_datetime(['2023-10-11 09:15']*2)))
        self.source = self.frame.drop(columns='decision').assign(strict_profit=[-.07,.1], strict_cash=[.02,.05],
            strict_profit_status='valid', strict_cash_status=['valid','no_disclosure'],
            strict_report_period='2023q2', strict_usable_from='2023-08-01T00:00:00+08:00',
            feature_available_at='2023-10-10T15:00:00+08:00')

    def test_negative_profit_and_missing_statement(self):
        out = attach_accrual(self.frame, self.source.iloc[::-1])
        self.assertAlmostEqual(out[FACTOR].iloc[0], -.09)
        self.assertTrue(pd.isna(out[FACTOR].iloc[1]))
        self.assertEqual(list(out.security_id), ['one','two'])

    def test_late_disclosure_mismatched_or_duplicate_key(self):
        for src in [self.source.assign(strict_usable_from='2023-10-11T00:00:00+08:00'),
                    self.source.iloc[:1], pd.concat([self.source,self.source])]:
            with self.assertRaises(ValueError):
                attach_accrual(self.frame, src)
