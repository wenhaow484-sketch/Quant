import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core.bulk_dataset import CORE_TABLES, compare_units, june_market_plan
from quant_core.bulk_storage import publish_bulk_pilot, query_bulk_pilot
from quant_core.config import PROJECT_ROOT, load_settings


class BulkDatasetTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(prefix='bulk-output-',dir=PROJECT_ROOT/'.tmp');self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        env=patch.dict(os.environ,{'QUANT_DATA_ROOT':str(self.root/'data')});env.start();self.addCleanup(env.stop)
        config=self.root/'config.toml';config.write_text('[paths]\ndata_root='+json.dumps((self.root/'data').as_posix()),encoding='utf-8')
        self.settings=load_settings(config)
        self.frame=pd.DataFrame({'stock_code':['000001.SZ']*2,'trade_date':pd.to_datetime(['2023-05-31','2023-06-01']),
                                 'close':[10.,11.],'research_ready':[False,False]})
        self.core={k:self.frame.copy() for k in CORE_TABLES}
        self.mart={'dataset':self.frame.copy()}
        self.report={'structural_pass':True,'research_ready':False,'inputs':[{'evidence':'synthetic'}]}

    def test_units_require_diversity_and_reject_wrong_scale_and_nonfinite(self):
        symbols=['000001.SZ','600000.SH','600519.SH','000001.SZ']
        dates=['2021-01-04','2023-06-01','2023-06-01','2022-01-04']
        native=pd.DataFrame({'stock_code':symbols,'trade_date':pd.to_datetime(dates),'open':[10.]*4,'high':[11.]*4,
            'low':[9.]*4,'close':[10.]*4,'volume':[10000.]*4,'amount':[100000.]*4,'evidence_id':['synthetic']*4})
        refs=[dict(stock_code=s,date=d,open=10.,high=11.,low=9.,close=10.,volume_lots=100.,amount_cny=100000.,
                   external_sha256='synthetic',native_evidence_id='synthetic') for s,d in zip(symbols,dates)]
        self.assertTrue(compare_units(native,refs)['verified'])
        self.assertFalse(compare_units(native,refs[:1])['verified'])
        bad=native.copy();bad.loc[0,'volume']=100.
        self.assertFalse(compare_units(bad,refs)['verified'])
        bad.loc[0,'volume']=float('nan')
        result=compare_units(bad,refs);self.assertFalse(result['verified']);json.dumps(result,allow_nan=False)

    def test_monthly_core_mart_publication_reuses_files_and_keeps_database_small(self):
        first=publish_bulk_pilot(self.settings,self.core,self.mart,self.report)
        second=publish_bulk_pilot(self.settings,self.core,self.mart,self.report)
        self.assertEqual(first['publication_id'],second['publication_id'])
        self.assertEqual((second['core']['created_partitions'],second['mart']['created_partitions']),(0,0))
        self.assertFalse(second['new_publication']);self.assertFalse(self.settings.catalog.exists())
        result=query_bulk_pilot(self.settings,'SELECT count(*) n FROM pilot_core.daily_prices p JOIN pilot_mart.dataset d USING(stock_code,trade_date)')
        self.assertEqual(result.iloc[0].n,2)
        self.assertFalse((self.settings.state/'writer.lock').exists())

    def test_failed_new_publication_rolls_back_views_and_pointer_without_deleting_old_data(self):
        first=publish_bulk_pilot(self.settings,self.core,self.mart,self.report)
        changed={k:f.copy() for k,f in self.core.items()};changed['daily_prices'].loc[1,'close']=99.
        def stop():raise RuntimeError('synthetic interruption')
        with self.assertRaises(RuntimeError):publish_bulk_pilot(self.settings,changed,self.mart,self.report,before_commit=stop)
        self.assertEqual(query_bulk_pilot(self.settings,'SELECT sum(close) n FROM pilot_core.daily_prices').iloc[0].n,21.)
        self.assertTrue(Path(first['core']['manifest']).exists())
        self.assertFalse((self.settings.state/'writer.lock').exists())
        second=publish_bulk_pilot(self.settings,changed,self.mart,self.report)
        self.assertNotEqual(first['publication_id'],second['publication_id'])
        old=query_bulk_pilot(self.settings,'SELECT sum(close) n FROM pilot_core.daily_prices',first['publication_id'])
        self.assertEqual(old.iloc[0].n,21.)

    def test_bad_quality_manifest_tampering_and_mutating_sql_are_rejected(self):
        with self.assertRaises(ValueError):publish_bulk_pilot(self.settings,self.core,self.mart,self.report|{'structural_pass':False})
        result=publish_bulk_pilot(self.settings,self.core,self.mart,self.report)
        with self.assertRaises(ValueError):query_bulk_pilot(self.settings,'DELETE FROM pilot_mart.dataset')
        Path(result['core']['manifest']).write_text('{}',encoding='utf-8')
        with self.assertRaises(ValueError):query_bulk_pilot(self.settings,'SELECT 1')

    def test_interrupted_manifest_write_keeps_publication_and_allows_retry(self):
        first=publish_bulk_pilot(self.settings,self.core,self.mart,self.report)
        changed={k:f.copy() for k,f in self.core.items()};changed['daily_prices'].loc[1,'close']=99.
        def stop(value,handle,**_):
            handle.write('{"partial":')
            raise KeyboardInterrupt('synthetic manifest interruption')
        with patch('quant_core.lake.json.dump',side_effect=stop):
            with self.assertRaises(KeyboardInterrupt):publish_bulk_pilot(self.settings,changed,self.mart,self.report)
        self.assertEqual(query_bulk_pilot(self.settings,'SELECT sum(close) n FROM pilot_core.daily_prices').iloc[0].n,21.)
        second=publish_bulk_pilot(self.settings,changed,self.mart,self.report)
        self.assertNotEqual(first['publication_id'],second['publication_id'])
        self.assertEqual(query_bulk_pilot(self.settings,'SELECT sum(close) n FROM pilot_core.daily_prices').iloc[0].n,109.)

    def test_full_month_plan_is_dry_and_reuses_verified_sample_coverage(self):
        pool=pd.DataFrame({'stock_code':['000001.SZ','002411.SZ','600000.SH'],
            'trade_date':pd.to_datetime(['2023-06-01']*3),'identity_warning':[False,False,False]})
        profiles=[{'method':m,'symbols':7,'raw_bytes':700,'rows':70} for m in
            ('get_stock_daily','get_stock_daily_post','get_st_list','get_suspended_list')]
        plan=june_market_plan(pool,{'input_profiles':profiles,'limitations':['synthetic'],
                                   'june_cached_symbols':['000001.SZ']})
        self.assertEqual(plan['stock_count'],3);self.assertEqual(plan['new_request_symbol_count'],2)
        self.assertFalse(plan['execution_authorized']);self.assertEqual(plan['full_market_price_requests_executed'],0)
        self.assertEqual({s for t in plan['price_tasks'] for s in t['params']['symbol']},{'002411.SZ','600000.SH'})


if __name__=='__main__':unittest.main()
