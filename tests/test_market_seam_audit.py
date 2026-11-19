import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd

from quant_core.market_factor_values import FACTORS
from quant_core.lake import json_new, parquet_new
from quant_core.market_factor_store import KIND as MARKET_KIND, write_object
from quant_core.market_month import file_reference
from quant_core.market_seam_audit import KEYS, audit, compare_month, load_audit, reconstruct_momentum
from quant_core.market_month_comparison import compare_observed, load_comparison, remember_before
from quant_core.published_experiments import PublicationReader


class MarketSeamAuditTests(unittest.TestCase):
    def setUp(self):
        self.days = pd.bdate_range('2019-05-30','2019-07-03').difference(pd.DatetimeIndex(['2019-06-07']))
        self.calendars = [d.strftime('%Y-%m-%d').tolist() for d in
                          (self.days[:2],self.days[2:21],self.days[21:])]
        self.frames = []
        for i,dates in enumerate(self.calendars):
            rows = []
            for day in dates:
                for stock in ('one','two'):
                    rows.append(dict(trade_date=pd.Timestamp(day),security_id=stock,
                                     stock_code='earlier' if stock=='two' and i==0 else stock,
                                     close_post=40.+self.days.get_loc(day),is_suspended=False,
                                     identity_warning=False))
            self.frames.append(pd.DataFrame(rows))

    def test_two_boundaries_and_all_codes_required(self):
        # Only the first target session needs both edges; the old alias lacks evidence on the first.
        verified = [{'one','two'},{'one','two'}]
        result = reconstruct_momentum(self.frames,self.calendars,verified)
        one = result.loc[result.security_id.eq('one')].iloc[0]
        two = result.loc[result.security_id.eq('two')].reset_index(drop=True)
        self.assertAlmostEqual(one.independent_value,61./41.-1.)
        self.assertEqual(one.start_date,self.days[1])
        self.assertTrue(np.isnan(two.independent_value.iloc[0]))
        self.assertAlmostEqual(two.independent_value.iloc[1],62./42.-1.)
        self.frames[1].loc[self.frames[1].security_id.eq('one'),'is_suspended'] = True
        result = reconstruct_momentum(self.frames,self.calendars,[{'one','two','earlier'},{'one','two'}])
        self.assertTrue(result.loc[result.security_id.eq('one'),'independent_value'].isna().all())

    def test_fixed_population_includes_missing_and_blocks_changed_keys(self):
        target = self.frames[-1]
        raw = reconstruct_momentum(self.frames,self.calendars,[{'one','two','earlier'},{'one','two'}])
        new = target[KEYS].assign(entry_candidate=target.security_id.eq('one'),mom_20_status='valid')
        for k in FACTORS:
            new[k] = raw.independent_value
        old = new.copy()
        old.loc[0,'mom_20'] = np.nan
        old.loc[0,'mom_20_status'] = 'unverified_adjustment_boundary'
        stats, detail = compare_month(old,new,raw)
        self.assertEqual((stats['rows'],stats['eligible'],stats['before'],stats['after']), (6,3,2,3))
        self.assertEqual((stats['seam_added'],stats['other_added'],len(detail)),(1,0,6))
        self.assertEqual(sum(d['added'] for d in stats['daily']),1)
        with self.assertRaisesRegex(ValueError,'keys_changed'):
            compare_month(old.iloc[:-1],new,raw)
        with self.assertRaisesRegex(ValueError,'candidates_changed'):
            compare_month(old,new.assign(entry_candidate=True),raw)
        with self.assertRaisesRegex(ValueError,'does_not_match_Core'):
            compare_month(old,new,raw.assign(independent_value=10.))
        with self.assertRaisesRegex(ValueError,'preexisting_value_changed'):
            compare_month(old.assign(mom_5=10.),new,raw)

    def test_month_receipt_survives_later_release_only_for_identical_month(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            settings = SimpleNamespace(warehouse=root,reports=root/'reports')
            period = '2019-07'
            reference = lambda record: write_object(settings,root/'releases',record)
            data = self.frames[-1][KEYS].assign(entry_candidate=True,mom_20_status='valid')
            values = reconstruct_momentum(self.frames,self.calendars,[{'one','two','earlier'},{'one','two'}])
            for factor in FACTORS:
                data[factor] = values.independent_value
            months = {cal[0][:7]:dict(source={'base_core':{'period':cal[0][:7]}},period=cal[0][:7],proofs=[],calendar=cal)
                      for cal in self.calendars}
            months[period].update(rows=len(data),eligible=len(data),source_key='old')
            prior = data.assign(mom_20=np.nan,mom_20_status='unverified_adjustment_boundary')
            parquet_new(prior,root/'before.parquet')
            months[period]['data'] = file_reference(settings,root/'before.parquet')
            body = dict(months=months,transition=None,kind=MARKET_KIND,research_ready=False)
            before = reference(body)
            parquet_new(data,root/'after.parquet')
            months[period].update(data=file_reference(settings,root/'after.parquet'),source_key='new',proofs=['verified'])
            after = reference(body)
            dfs = dict(zip(months,self.frames,strict=True))
            with patch('quant_core.market_seam_audit.read_market_month',side_effect=lambda reader,p,source,t:dfs[p]), \
                 patch('quant_core.market_seam_audit.proven_symbols',return_value={'one','two','earlier'}), \
                 patch('quant_core.market_seam_audit.baseline_plan',return_value={'market_release':before}):
                self.assertIsNone(load_audit(settings,after,period))
                result = audit(settings,before,after,[period])
                ref, stats = load_audit(settings,reference(body|dict(generation=2)),period)
                self.assertEqual(result[period],ref)
                self.assertEqual(stats['seam_added'],len(data))
                reader = PublicationReader(settings)
                self.assertIsNone(compare_observed(reader,after,months[period]))
                self.assertEqual(remember_before(reader,before,period),before)
                with self.assertRaisesRegex(ValueError,'already_has'):
                    remember_before(reader,after,period)
                self.assertEqual(compare_observed(reader,after,months[period]),ref)
                self.assertIsNone(compare_observed(reader,after,months[period]))
                self.assertEqual(load_comparison(reader,months[period])[1]['added'],len(data))
                self.assertIsNone(load_comparison(reader,reader.json(before)['months'][period]))
                self.assertTrue(reader.file(stats['detail']).is_file())
                self.assertEqual(audit(settings,before,after,[period]),result)
                self.assertIsNone(load_audit(settings,before,period))
                legacy = settings.reports/stats['kind']/'months'/period/stats['month_key']
                legacy.mkdir()
                json_new(legacy/'receipt.json',ref)
                with patch('quant_core.market_seam_audit.implementation',return_value='revision2'), \
                     patch('quant_core.market_seam_audit.LOADED_IMPLEMENTATION','revision2'):
                    self.assertEqual(load_audit(settings,after,period)[0],ref)
                    self.assertIsNone(load_audit(settings,after,period,version='revision2'))
                    recovered = audit(settings,before,after,[period])
                    self.assertNotEqual(recovered,result)
                    self.assertEqual(load_audit(settings,after,period)[0],recovered[period])
                    self.assertEqual(load_audit(settings,after,period,version=stats['audit_implementation_sha256'])[0],ref)
                    self.assertTrue(reader.file(reader.json(ref)['detail']).is_file())
