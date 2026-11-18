import unittest

import numpy as np
import pandas as pd

from quant_core.early_history import stage_jobs
from quant_core.selection_industry import historical_sector_feature, retrospective_map
from quant_core.selection_size_control import residual_scores
from quant_core.selection_style import exposures, quintiles, segments


class StyleAttributionTest(unittest.TestCase):
    def test_rank_ties_missing_and_neutralization(self):
        frame = pd.DataFrame({'trade_date':[1,1,1,1,2], 'size':[1.,2.,3.,np.nan,2.],
                              'score':[2.,4.,6.,8.,10.]})
        np.testing.assert_allclose(residual_scores(frame),[4.,4.,4.,8.,10.])
        equal = pd.Series([1.,1.,3.,np.nan])
        self.assertEqual(list(quintiles(equal,pd.Series([1]*4))),[2,2,5,0])

    def test_sector_anchor_bounds_and_conflict(self):
        dates = pd.date_range('2025-01-01',periods=4)
        scope = pd.DataFrame({'date':dates,'stock_code':'A'})
        intervals = pd.DataFrame({'stock_code':['A','A'], 'from_date':[dates[0],dates[1]],
                                  'until_date':[dates[2],pd.NaT],'anchor':[dates[2],dates[2]],'sector':['X','Y']})
        result = retrospective_map(scope,intervals)
        self.assertEqual(result.sector.fillna('未知').tolist(),['X','未知','Y','未知'])
        with self.assertRaisesRegex(ValueError,'time_unverified'):
            historical_sector_feature({'source_available_at_verified':False}, result, dates[3])

    def test_trade_segments_follow_original_lot(self):
        days = pd.DatetimeIndex(['2025-01-02','2025-01-03'])
        signals = pd.DatetimeIndex(['2024-12-31','2025-01-02'])
        holdings = pd.DataFrame({'phase':0,'date':days,'security_id':'id','signal_date':signals,'signal_code':'A'})
        detail = pd.DataFrame({'phase':[0],'date':[days[1]],'security_id':['id'],'prior_x':[100.],
            'value_x':[100.], 'prior_h':[10.], 'value_h':[0.], 'economic_units_x':[1.],
            'prior_equity_x':[1000.],'traded_open_x':[110.],'traded_open_h':[np.nan],'gross_x':[.015]})
        fills = pd.DataFrame({'phase':0,'date':days[1],'security_id':'id','status':'simulated',
                              'side':['sell','buy'],'signal_date':signals,'fee':[2.,3.],'slippage':0.})
        got = segments(detail,holdings,fills,days,'XGBoost').set_index(['component','signal_date']).amount
        self.assertAlmostEqual(got['common',signals[0]],.01)
        self.assertAlmostEqual(got['xgb_only',signals[1]],.005)
        self.assertAlmostEqual(got['cost',signals[0]],-.002)
        self.assertAlmostEqual(got['cost',signals[1]],-.003)

    def test_seam_precedes_dependent_mart(self):
        tasks = [{'kind':'mart','job_id':'mart:2020-12','period':'2020-12'},
                 {'kind':'mart','job_id':'mart:2021-01','period':'2021-01'},
                 {'kind':'bridge','job_id':'bridge:2020-12:2021-01','period':'2021-01'}]
        self.assertEqual(stage_jobs({'tasks':tasks},'joins'),['bridge:2020-12:2021-01','mart:2020-12'])


if __name__ == '__main__':
    unittest.main()
