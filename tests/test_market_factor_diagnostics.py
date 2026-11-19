import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np
import pandas as pd

from quant_core.config import load_settings
from quant_core.lake import json_new, parquet_new
from quant_core.market_factor_diagnostics import measure_month, quote_chains, run_diagnostic, saved_diagnostics
from quant_core.market_month import file_reference
from quant_core.published_experiments import PublicationReader


class HistoricalQuoteDiagnostics(unittest.TestCase):
    def test_pinned_run_preserves_unreleased_month_and_unknown_next_session(self):
        with TemporaryDirectory() as root, patch.dict('os.environ', {'QUANT_DATA_ROOT':root}):
            settings = load_settings()
            settings.reports.mkdir(parents=True)
            day = pd.Timestamp('2019-07-31')
            frame = pd.DataFrame(dict(security_id=['id'+str(i) for i in range(27)],
                stock_code=['code'+str(i) for i in range(27)], trade_date=day, entry_candidate=True,
                feature_available_at=(day+pd.Timedelta(hours=15, minutes=1)).tz_localize('Asia/Shanghai'),
                earliest_decision_at=pd.NaT, mom_5=np.arange(27, dtype=float)))
            data = settings.mart/'month.parquet'
            parquet_new(frame, data)
            version = settings.reports/'market.json'
            json_new(version, dict(kind='market_factor_history_v1',periods=['2019-07','2019-08'], sources={}, months={'2019-07':{
                'source':{'base_core':'test'}, 'data':file_reference(settings,data)}}))
            ref = file_reference(settings, version)
            with patch('quant_core.market_factor_diagnostics.label_sources', return_value={}):
                report_ref = run_diagnostic(settings, ref, 'mom_5', '2019-07-31','2019-08-02','2019-08-02',5,5)
            reader = PublicationReader(settings)
            report = reader.json(report_ref)
            self.assertEqual(report['periods']['2019-08']['status'], 'pending_market')
            self.assertEqual(report['periods']['2019-07']['status'], 'pending_labels')
            self.assertEqual(report['market'], ref)
            self.assertEqual(saved_diagnostics(settings), [(report_ref, report)])
            import duckdb
            with duckdb.connect() as con:
                row = con.read_parquet(str(reader.file(report['outputs']['daily']))).df().iloc[0]
            self.assertEqual((row.candidates,row.factor_valid,row.no_clock), (27,27,27))

    def test_maturity_does_not_change_candidates_or_form_groups(self):
        day = pd.Timestamp('2018-03-01')
        maturity = pd.Timestamp('2018-03-12 15:01', tz='Asia/Shanghai')
        frame = pd.DataFrame(dict(trade_date=day, value=np.arange(43, dtype=float),
            eligible=[True]*42+[False], maturity=maturity, entry=day+pd.Timedelta(days=1),
            exit=maturity.tz_localize(None).normalize(), valid=True, target=np.arange(43)/100.))
        frame.loc[0, 'value'] = np.nan
        frame.loc[1, 'valid'] = False
        before, unobserved = measure_month(frame, day, day, maturity-pd.Timedelta(seconds=1), 5, has_labels=True)
        after, observed = measure_month(frame, day, day, maturity, 5, has_labels=True)
        self.assertEqual((before[0]['universe'],before[0]['candidates'],before[0]['factor_valid']), (43,42,41))
        self.assertEqual((before[0]['immature'], before[0]['pairs']), (42,0))
        self.assertEqual((after[0]['invalid_mature'], after[0]['pairs']), (1,40))
        self.assertAlmostEqual(after[0]['ic'], 1)
        self.assertAlmostEqual(after[0]['rank_ic'], 1)
        self.assertEqual([r['selected'] for r in unobserved], [r['selected'] for r in observed])
        self.assertTrue(quote_chains(pd.DataFrame(unobserved)).quote_nav.isna().all())

    def test_disconnected_months_never_compound_across_absent_quotes(self):
        frame = pd.DataFrame(dict(quantile=[1]*5, selected=2, observed=[2,2,1,2,2], quote_return=.1,
                                 trade_date=pd.to_datetime(['2018-03-01','2018-03-05','2018-03-08','2018-03-12','2019-01-02']),
                                 entry_date=pd.to_datetime(['2018-03-02','2018-03-06','2018-03-09','2018-03-13','2019-01-03']),
                                 realization_date=pd.to_datetime(['2018-03-06','2018-03-09','2018-03-13','2018-03-16','2019-01-07'])))
        paths = quote_chains(frame)
        np.testing.assert_allclose(paths.quote_nav,[1.1,1.21,np.nan,1.1,1.1], equal_nan=True)
        self.assertTrue((paths.realization_date > paths.trade_date).all())
        self.assertEqual(paths.path_start.nunique(), 3)

    def test_missing_label_release_preserves_factor_coverage(self):
        day = pd.Timestamp('2019-07-01')
        rows = pd.DataFrame(dict(trade_date=day, eligible=True, value=np.arange(25), target=np.nan,
                                 valid=False, maturity=pd.NaT, entry=pd.NaT, exit=pd.NaT))
        daily, groups = measure_month(rows, day, day, pd.Timestamp('2020-01-01',tz='UTC'),10,has_labels=False)
        self.assertEqual((daily[0]['pairs'],daily[0]['factor_valid'],daily[0]['no_clock']), (0,25,25))
        self.assertFalse(daily[0]['label_release'])
        self.assertEqual(sum(r['selected'] for r in groups), 25)
