"""合成边界/隔离缓存验收；不证明真实数据PIT或账号权限。"""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import duckdb
import pandas as pd

from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.lake import Lake, sha256, json_new
from quant_core.bulk_month import fingerprint
from quant_core.market_month import file_reference
from quant_core.provider import ProviderError, PandaDataProvider
from quant_core.reference_data import collect, validate_request, ReferenceProvider
from quant_core.reference_build import load_reference_plan, read_reference
from quant_core.reference_quality import (check_keys, equal_split, index_prices, share_capital,
    historical_industry_for_use, financial_versions_asof, left_join_preserving, read_raw)
from quant_core.replay_inputs import FrozenReader
from quant_core.reference_diagnostics import benchmark_comparison


class FakeProvider:
    meta = {'sdk_version': 'synthetic'}
    sensitive_values = ()
    def __init__(self, errors=0): self.calls=0; self.errors=errors
    def __enter__(self): return self
    def __exit__(self,*_): return False
    def transfer_metrics(self): return []
    def fetch(self,method,params):
        self.calls+=1
        if self.calls <= self.errors: raise ProviderError('network_or_timeout')
        return pd.DataFrame(dict(symbol=['000001.SZ'],date=['20230103'],total=[100.]))


class ReferenceTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(prefix='reference-',dir=PROJECT_ROOT/'.tmp')
        self.addCleanup(temp.cleanup);self.root=Path(temp.name)
        isolate = patch.dict(os.environ, {'QUANT_DATA_ROOT': str(self.root / 'data')})
        isolate.start()
        self.addCleanup(isolate.stop)
        p=self.root/'config.toml';p.write_text('[paths]\ndata_root='+json.dumps((self.root/'data').as_posix()),encoding='utf-8')
        self.settings=load_settings(p)
        self.task=dict(id='synthetic',method='get_share_float',params=dict(symbol=['000001.SZ'],start_date='2023-01-03',end_date='2023-01-03',fields=[]))

    def test_exact_plan_no_new_methods_or_credentials(self):
        p=ReferenceProvider(self.settings,[self.task])
        self.assertEqual(p._params(self.task['method'],self.task['params'])['start_date'],'20230103')
        with self.assertRaises(ProviderError):p._params('get_share_float',dict(self.task['params'],end_date='2023-01-04'))
        for bad in [dict(self.task['params'],password='not-real'),dict(self.task['params'],symbol=['835185.BJ']),dict(self.task['params'],fields=3)]:
            with self.assertRaises((ValueError,ProviderError)):validate_request('get_share_float',bad)
        with self.assertRaises(ProviderError):PandaDataProvider(self.settings)._params('get_share_float',self.task['params'])
        with self.assertRaises(ValueError):validate_request('get_fina_performance',dict(symbol=['000001.SZ'],info_date='2024-01-01',end_quarter='2024q4'))

    def test_cache_resume_and_old_snapshot_preserved(self):
        fake=FakeProvider()
        first=collect(self.settings,[self.task],provider=fake,progress=lambda x:None)
        report=json.loads(first.read_text(encoding='utf-8'));self.assertEqual(fake.calls,1)
        second=FakeProvider(errors=10)
        again=collect(self.settings,[self.task],provider=second,progress=lambda x:None)
        self.assertEqual(second.calls,0)
        self.assertTrue(json.loads(again.read_text(encoding='utf-8'))['results'][0]['reused'])
        reader=FrozenReader(self.settings);f,m=read_raw(reader,report['results'][0]['record']);self.assertEqual(len(f),1)
        with duckdb.connect(str(self.settings.catalog),read_only=True) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM raw_batches').fetchone()[0],1)
            self.assertEqual(c.execute('SELECT count(*) FROM current_snapshot').fetchone()[0],0)

    def test_selected_refresh_appends_a_receipt_and_preserves_other_batches(self):
        sibling = dict(self.task, id='sibling', params=dict(self.task['params'], symbol=['000002.SZ']))
        tasks = [self.task, sibling]
        first = collect(self.settings, tasks, provider=FakeProvider(), progress=lambda _: None)
        initial = json.loads(first.read_bytes())['results']
        refreshed = FakeProvider()
        second = collect(self.settings, tasks, refresh_tasks=['sibling'], provider=refreshed, progress=lambda _: None)
        current = json.loads(second.read_bytes())['results']
        self.assertEqual(refreshed.calls, 1)
        self.assertEqual(current[0]['record'], initial[0]['record'])
        self.assertNotEqual(current[1]['record'], initial[1]['record'])
        self.assertEqual(json.loads(first.read_bytes())['results'], initial)

    def test_failed_request_not_cached_or_published_and_recovers(self):
        path=collect(self.settings,[self.task],provider=FakeProvider(10),max_attempts=1,progress=lambda x:None)
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['results'][0]['status'],'ERROR')
        with Lake(self.settings) as lake:self.assertIsNone(lake.cached(self.task['method'],self.task['params']))
        recovered=collect(self.settings,[self.task],provider=FakeProvider(),progress=lambda x:None)
        self.assertEqual(json.loads(recovered.read_text(encoding='utf-8'))['results'][0]['status'],'OK')
        self.assertFalse(list(self.settings.core.rglob('manifest.json')))

    def test_corrupt_raw_and_conflicting_references_rejected(self):
        p=collect(self.settings,[self.task],provider=FakeProvider(),progress=lambda x:None)
        record=json.loads(p.read_text(encoding='utf-8'))['results'][0]['record']
        reader=FrozenReader(self.settings);_,meta=read_raw(reader,record)
        ref=dict(path=record['manifest_path'],sha256='0'*64)
        with self.assertRaises(ValueError):reader.json(ref)
        (self.settings.warehouse/meta['parquet_path']).write_bytes(b'corrupt')
        with self.assertRaises(ValueError):read_raw(FrozenReader(self.settings),record)

    def test_consecutive_errors_stop_new_requests(self):
        tasks=[dict(self.task,id=str(i),params=dict(self.task['params'],fields=[str(i)])) for i in range(7)]
        fake=FakeProvider(10)
        p=collect(self.settings,tasks,provider=fake,max_attempts=1,progress=lambda x:None)
        self.assertEqual(fake.calls,3)
        r=json.loads(p.read_text(encoding='utf-8'))
        self.assertEqual(r['results'][-1]['category'],'not_attempted_after_consecutive_errors')

    def test_split_rejects_missing_duplicate_and_value_conflict(self):
        f=pd.DataFrame(dict(symbol=['000001.SZ']*2,date=['20230103','20230104'],value=[1,2]))
        self.assertEqual(equal_split(f,[f.iloc[:1],f.iloc[1:]],['symbol','date'])['rows'],2)
        for parts in [[f.iloc[:1]],[f,f],[f.assign(value=3)]]:
            with self.assertRaises((ValueError,AssertionError)):equal_split(f,parts,['symbol','date'])

    def test_index_requires_whole_calendar_and_valid_prices(self):
        cal=pd.to_datetime(['2022-12-30','2023-01-03'])
        f=pd.DataFrame(dict(symbol=['000300.SH']*2,date=['20221230','20230103'],open=[9.,10.],close=[10.,11.],high=[10.,11.],low=[9.,10.],pre_close=[9.,10.]))
        self.assertEqual(len(index_prices(f,['000300.SH'],cal,'2022-12-30','2023-01-03')),2)
        for bad in [f.iloc[:1],f.assign(close=[0,11]),f.assign(date=['20221230','20230102'])]:
            with self.assertRaises(ValueError):index_prices(bad,['000300.SH'],cal,'2022-12-30','2023-01-03')

    def _capital(self):
        anchor=pd.DataFrame(dict(security_id=['SZSE:300114']*2,stock_code=['300114.SZ','302132.SZ'],trade_date=pd.to_datetime(['2023-01-03','2023-01-04'])))
        raw=pd.DataFrame(dict(symbol=['300114.SZ'],date=['20230103'],total=[100.],total_a=[80.],circulation_a=[60.],free_circulation=[30.],non_circulation_a=[20.],preferred_shares=[0.]))
        return raw,anchor,anchor[['stock_code','trade_date']].assign(close=[5.,6.])

    def test_same_day_unadjusted_cap_units_identity_and_missing(self):
        out=share_capital(*self._capital())
        self.assertEqual(out.total_cap_a_quote_cny.iloc[0],500.)
        self.assertEqual(out.a_share_cap_cny.iloc[0],400.)
        self.assertEqual(out.circulating_a_cap_cny.iloc[0],300.)
        self.assertTrue(out.mixed_share_classes.iloc[0])
        self.assertTrue(pd.isna(out.total_cap_a_quote_cny.iloc[1]))
        self.assertEqual(out.missing_reason.iloc[1],'share_key_absent')
        self.assertEqual(out.security_id.nunique(),1)

    def test_future_share_record_cannot_backfill_and_invalid_kept(self):
        raw,anchor,price=self._capital(); future=raw.assign(symbol='302132.SZ',date='20230104',total=1000.)
        before=share_capital(raw,anchor,price); after=share_capital(pd.concat([raw,future]),anchor,price)
        self.assertEqual(before.total_cap_a_quote_cny.iloc[0],after.total_cap_a_quote_cny.iloc[0])
        out=share_capital(raw.assign(circulation_a=800.),anchor,price)
        self.assertEqual(len(out),2);self.assertTrue(out.total_cap_a_quote_cny.isna().all())
        self.assertEqual(out.missing_reason.iloc[0],'invalid_share_structure')

    def test_left_join_denominator_and_duplicate_rejected(self):
        base=pd.DataFrame(dict(key=[2,1,3]));right=pd.DataFrame(dict(key=[1],value=[4]))
        out=left_join_preserving(base,right,['key']);self.assertEqual(out.key.tolist(),[2,1,3]);self.assertEqual(out.value.isna().sum(),2)
        with self.assertRaises(ValueError):left_join_preserving(base,pd.concat([right,right]),['key'])

    def test_industry_current_snapshot_cannot_be_historical(self):
        f=pd.DataFrame(dict(industry=['bank']))
        self.assertEqual(len(historical_industry_for_use(f,purpose='current_description',evidence={})),1)
        for purpose in ['historical_exposure','historical_feature']:
            with self.assertRaises(ValueError):historical_industry_for_use(f,purpose=purpose,evidence={})
        with self.assertRaises(ValueError):historical_industry_for_use(f,purpose='historical_feature',evidence={'historical_intervals_verified':True})

    def test_industry_half_open_boundaries_and_overlaps(self):
        f=pd.DataFrame(dict(security_id=['a','a'],reference=['sws_2021']*2,level=['L1']*2,
            in_date=['2021-01-01','2021-07-30'],out_date=['2021-07-30',None]))
        evidence={'historical_intervals_verified':True}
        self.assertEqual(len(historical_industry_for_use(f,purpose='historical_exposure',evidence=evidence)),2)
        with self.assertRaises(ValueError):historical_industry_for_use(f.assign(out_date=['2021-08-01',None]),purpose='historical_exposure',evidence=evidence)

    def test_report_period_is_not_announcement_and_revisions_cannot_backfill(self):
        f=pd.DataFrame(dict(security_id=['a','a'],report_period=['2022-12-31']*2,statement_scope=['consolidated']*2,
            version_id=['v1','v2'],announced_at=['2023-03-01','2024-03-01'],available_at=['2023-03-02','2024-03-02'],value=[1,2]))
        with self.assertRaises(ValueError):financial_versions_asof(f,'2023-05-01')
        self.assertEqual(financial_versions_asof(f,'2023-05-01',semantics_verified=True).value.tolist(),[1])
        self.assertEqual(financial_versions_asof(f,'2023-01-01',semantics_verified=True).value.tolist(),[])

    def test_config_strict_and_unqualified_usage_rejected(self):
        source=PROJECT_ROOT/'config/research_reference_v1.json';v=json.loads(source.read_text(encoding='utf-8'))
        for delta in [dict(extra=True),dict(share_use='historical_feature'),dict(share_batch_size=True),dict(index_symbols=['000001.SH'])]:
            p=self.root/'plan.json';p.write_text(json.dumps(v|delta),encoding='utf-8')
            with self.assertRaises(ValueError):load_reference_plan(p)

    def test_benchmark_start_at_open_costs_not_removed_and_missing_days_rejected(self):
        days=pd.to_datetime(['2025-01-02','2025-01-03'])
        nav=pd.DataFrame(dict(strategy=['M0','M0'],phase=[0,0],date=days,equity=[900000.,990000.]))
        idx=pd.DataFrame(dict(index_code=['000300.SH']*2,trade_date=days,open=[100.,105.],close=[105.,110.]))
        rows,paths=benchmark_comparison(nav,idx)
        self.assertAlmostEqual(rows.strategy_net_return.iloc[0],-.01)
        self.assertAlmostEqual(rows.index_price_return.iloc[0],.10)
        self.assertAlmostEqual(rows.return_difference_pp.iloc[0],-11.)
        with self.assertRaises(ValueError):benchmark_comparison(nav,idx.iloc[:1])

    def test_shared_reader_covers_provenance_and_rejects_incomplete_or_changed_source(self):
        plan={'synthetic': True}
        digest=fingerprint(plan)
        root=self.settings.core/'research_reference_v1'/digest
        root.mkdir(parents=True)
        source=self.settings.data_root/'synthetic-input.txt';source.write_text('synthetic source',encoding='utf-8')
        output=root/'synthetic-output.txt';output.write_text('synthetic output',encoding='utf-8')
        manifest=dict(schema_version=1,kind='research_reference_dataset_v1',status='complete',research_ready=False,
            plan=plan,plan_hash=digest,protected_inputs=[dict(path=source.relative_to(self.settings.data_root).as_posix(),sha256=sha256(source),root='data_root')],
            outputs={'synthetic':file_reference(self.settings,output)})
        path=root/'manifest.json';json_new(path,manifest)
        reader=FrozenReader(self.settings)
        read_reference(self.settings,file_reference(self.settings,path),reader=reader)
        self.assertEqual(set(reader.inputs),{path,source,output})
        reader.confirm_unchanged()
        broken=root/'incomplete.json';json_new(broken,manifest|{'status':'failed'})
        with self.assertRaises(ValueError):read_reference(self.settings,file_reference(self.settings,broken))
        source.write_text('changed source',encoding='utf-8')
        with self.assertRaises(ValueError):reader.confirm_unchanged()
        with self.assertRaises(ValueError):read_reference(self.settings,file_reference(self.settings,path))


if __name__ == '__main__':unittest.main()
