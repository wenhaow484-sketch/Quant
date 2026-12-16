import tempfile
import unittest
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from quant_core.lake import parquet_new
from quant_core.market_factor_values import assign_chains,coverage,rolling_factors


class MarketFactorHistoryTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1]/'.tmp'
        scratch.mkdir(exist_ok=True)
        directory = tempfile.TemporaryDirectory(prefix='mf',dir=scratch)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.days = pd.bdate_range('2020-12-01','2021-01-29').delete(14)
        self.period = '2021-01'
        self.frame = pd.DataFrame(dict(stock_code='000001.SZ',security_id='stable',trade_date=self.days,
            entry_candidate=True,is_suspended=False,identity_warning=False,units_verified=True,
            trade_status_native='0',close_post=np.arange(100.,100+len(self.days)),
            amount_cny=np.arange(1.,1+len(self.days)),post_chain='2020-12'))

    def calculate(self, frame):
        path = self.root/'input.parquet'
        parquet_new(frame,path)
        with duckdb.connect() as con:
            return rolling_factors(con,[str(path)],self.days,self.period)

    def test_mature_history_seam_and_timing(self):
        result = self.calculate(self.frame)
        index = self.days.get_loc(pd.Timestamp('2021-01-11'))
        row = result.loc[result.trade_date.eq(self.days[index])].iloc[0]
        for h in (5,10,20):
            self.assertAlmostEqual(row[f'mom_{h}'],(100+index)/(100+index-h)-1)
        r = self.frame.close_post.pct_change().iloc[index-19:index+1]
        self.assertAlmostEqual(row.realized_vol_20,r.std()*np.sqrt(252))
        self.assertAlmostEqual(row.amount_ratio_5_20,np.log(self.frame.amount_cny.iloc[index-4:index+1].mean()/
                                                           self.frame.amount_cny.iloc[index-24:index-4].mean()))

    def test_unverified_seam_keeps_plain_amount_and_recovers_month_local_values(self):
        self.frame.loc[self.frame.trade_date.ge('2021-01-01'),'post_chain'] = self.period
        result = self.calculate(self.frame)
        warm = result.iloc[4]
        self.assertEqual(warm.mom_5_status,'unverified_adjustment_boundary')
        self.assertEqual(warm.realized_vol_20_status,'unverified_adjustment_boundary')
        self.assertTrue(np.isfinite(warm.amount_ratio_5_20))
        self.assertTrue(np.isfinite(result.iloc[5].mom_5))
        self.assertTrue(np.isfinite(result.iloc[20].realized_vol_20))

    def test_missing_membership_suspension_and_eligible_denominator(self):
        frame = self.frame.drop(index=25).copy()
        frame.loc[27,'is_suspended'] = True
        frame.loc[27,'entry_candidate'] = False
        frame.loc[28,'units_verified'] = False
        result = self.calculate(frame)
        self.assertTrue(result.loc[result.trade_date.eq(self.days[26]),'mom_5'].isna().all())
        self.assertTrue(result.loc[result.trade_date.eq(self.days[30]),'realized_vol_20'].isna().all())
        summary, quality = coverage(result,self.period)
        self.assertEqual(summary['mom_5']['eligible'],len(result)-1)
        self.assertEqual(sum(summary['mom_5']['reasons'].values()),len(result)-1)
        self.assertTrue(any(d['eligible']==0 for d in quality['daily']))

    def test_verified_chain_requires_both_actual_codes(self):
        old = self.frame.iloc[:1][['security_id','stock_code','post_chain']].copy()
        current = old.assign(stock_code='000002.SZ')
        assign_chains(current,self.period,old,{'000002.SZ'})
        self.assertEqual(current.post_chain.item(),self.period)
        assign_chains(current,self.period,old,{'000001.SZ','000002.SZ'})
        self.assertEqual(current.post_chain.item(),'2020-12')

    def test_incremental_release_keeps_old_versions_and_failed_month_out_of_current(self):
        from unittest.mock import patch
        from quant_core.config import load_settings
        from quant_core.market_factor_store import current_market,sync_market,write_object
        from quant_core.post_open_core import BRIDGE_POLICY
        from quant_core.published_experiments import PublicationReader
        config = self.root/'config.toml'
        config.write_text('[paths]\ndata_root="'+self.root.as_posix()+'"',encoding='utf8')
        settings = load_settings(config)
        # A normal test runner may provide a warehouse override for its entire suite.
        from dataclasses import replace
        warehouse = self.root/'warehouse'
        settings = replace(settings,data_root=self.root,warehouse=warehouse,reports=warehouse/'reports',mart=warehouse/'mart')
        sources = {'2020-12':{'base_core':{'period':'2020-12'},'open_selection':'dec'}}
        refs = {'checkpoint':1}
        edges = {}
        def month(reader,period,source,transition):
            if period=='2021-04':
                return self.frame.iloc[[0]].assign(trade_date=pd.Timestamp('2021-04-01'))
            return self.frame.loc[self.frame.trade_date.dt.strftime('%Y-%m').eq(period)].copy()
        def calendar(reader,period,source):
            if period=='2021-04':
                return ['2021-04-01'],None
            dates = self.days[self.days.strftime('%Y-%m')==period]
            return dates.strftime('%Y-%m-%d').tolist(), '2021-01-01' if period=='2020-12' else None
        with (patch('quant_core.market_factor_store.history_sources',
                    side_effect=lambda reader:(sources,edges,None,refs.copy())),
              patch('quant_core.market_factor_store.read_market_month',side_effect=month) as load,
              patch('quant_core.market_factor_store.calendar_for',side_effect=calendar)):
            first = sync_market(settings)
            self.assertEqual(first,sync_market(settings))
            # An automatic follow-up must leave the previous version pinned on an import-only upgrade.
            changed = {'module.py': 'new'}
            with patch('quant_core.market_factor_store.producer', return_value=changed), \
                    patch('quant_core.market_factor_store.LOADED_PRODUCER', changed):
                self.assertEqual(first, sync_market(settings, source_updates_only=True))
            self.assertEqual(load.call_count,1)
            sources['2021-01'] = {'base_core':{'period':'2021-01'},'open_selection':'jan'}
            sources['2021-04'] = {'base_core':{'period':'2021-04'}}
            refs['checkpoint'] = 2
            load.side_effect = ValueError('invalid evidence')
            with self.assertRaisesRegex(ValueError,'invalid evidence'):
                sync_market(settings)
            self.assertEqual(current_market(settings)[0],first)
            load.side_effect = month
            second = sync_market(settings)
            self.assertNotEqual(first,second)
            reader = PublicationReader(settings)
            old = reader.json(first)['months']['2020-12']
            self.assertEqual(old,reader.json(second)['months']['2020-12'])
            self.assertTrue(reader.file(old['data']).is_file())

            # 同一批 Core 增加接缝；右月重新计算，之后的独立月份沿用旧分区。
            proof = dict(kind=BRIDGE_POLICY,periods=['2020-12','2021-01'],
                         core_references=['dec','jan'],expected_keys=2,verified_keys=2,
                         symbols=['000001.SZ'],**{'pass':True})
            edges['2020-12:2021-01'] = [write_object(settings,settings.reports/'fixture',proof)]
            refs['market_seams'] = write_object(settings,settings.reports/'fixture',{'seams':{'edge':'frozen'}})
            third = sync_market(settings)
            previous,current = (reader.json(r)['months'] for r in (second,third))
            self.assertGreater(current['2021-01']['summary']['mom_20']['valid'],previous['2021-01']['summary']['mom_20']['valid'])
            self.assertEqual(current['2021-04'],previous['2021-04'])
            self.assertEqual(current['2020-12'],old)
            refs.pop('market_seams')
            with self.assertRaisesRegex(ValueError,'接缝缺失'):
                sync_market(settings)
            self.assertEqual(current_market(settings)[0],third)
