import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import pandas as pd

from quant_core.frozen_inputs import frozen_history_inputs, read_published_comparison
from quant_core.lake import json_new, parquet_new, sha256
from quant_core.market_month import file_reference
from quant_core.replay_inputs import FrozenReader, load_execution_bars
from quant_core.contract_replay import new_run_directory
from quant_core.bulk_month import fingerprint


class FrozenInputTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        warehouse = root/'warehouse_v1'
        warehouse.mkdir()
        self.settings = SimpleNamespace(data_root=root,warehouse=warehouse)
        dates = pd.date_range('2025-01-01','2025-01-31')
        frame = pd.DataFrame(dict(nature_date=dates.strftime('%Y%m%d'),is_trade=(dates.dayofweek<5).astype(int).astype(str)))
        params = dict(start_date='20250101',end_date='20250131',exchange='SH')
        cached = root/'calendar.json'
        json_new(cached,dict(call=dict(method='get_trade_cal',params=params,recorded_at='2025-02-01T00:00:00Z'),frame=frame.to_dict(orient='split')))
        manifest = root/'calendar_manifest.json'
        json_new(manifest,dict(files={'calendar.json':sha256(cached)}))
        self.calendar = dict(kind='legacy',path='calendar.json',sha256=sha256(cached),manifest='calendar_manifest.json',
            manifest_sha256=sha256(manifest),method='get_trade_cal',params=params)
        quality = self.write('quality.json',dict(period='2025-01',calendar_source=dict(reference=self.calendar)))
        item = dict(base_core=dict(quality=quality),daily_coverage=[dict(trade_date=str(d.date())) for d in dates[dates.dayofweek<5]])
        self.acceptance = self.write('v1.json',dict(kind='history_completion_batch_acceptance_v1',**{'pass':True},
            monthly={'2025-01':item},completed_open_close_boundaries={}))

    def write(self,name,value):
        path = self.settings.warehouse/name
        json_new(path,value)
        return file_reference(self.settings,path)

    def test_current_recommendation_changes_without_invalidating_v1(self):
        state = self.settings.warehouse/'current.json'
        state.write_text(json.dumps({'recommended':'v1'}))
        before = frozen_history_inputs(self.settings,self.acceptance)
        state.write_text(json.dumps({'recommended':'v2'}))
        after = frozen_history_inputs(self.settings,self.acceptance)
        self.assertTrue(before[3].equals(after[3]))
        self.assertEqual(before[4],after[4])
        state.unlink()
        self.assertTrue(before[3].equals(frozen_history_inputs(self.settings,self.acceptance)[3]))

    def test_missing_or_changed_calendar_rejected(self):
        path = self.settings.data_root/'calendar.json'
        path.write_text('{}')
        with self.assertRaises(ValueError):
            frozen_history_inputs(self.settings,self.acceptance)
        path.unlink()
        with self.assertRaises(FileNotFoundError):
            frozen_history_inputs(self.settings,self.acceptance)

    def test_frozen_calendar_conflicts_with_coverage_rejected(self):
        value=json.loads((self.settings.warehouse/'v1.json').read_text())
        value['monthly']['2025-01']['daily_coverage'].pop()
        other=self.write('bad_coverage.json',value)
        with self.assertRaisesRegex(ValueError,'日期冲突'):
            frozen_history_inputs(self.settings,other)

    def test_same_path_different_frozen_reference_rejected(self):
        reader=FrozenReader(self.settings)
        reader.file(self.acceptance)
        with self.assertRaisesRegex(ValueError,'引用冲突'):
            reader.file(dict(path=self.acceptance['path'],sha256='0'*64))

    def test_new_code_does_not_invalidate_view_and_outputs_still_verified(self):
        output=self.write('result.json',dict(nav=123))
        report=dict(kind='backtest_contract_comparison_v1',status='complete',research_ready=False,
            protected_inputs=[self.acceptance],outputs={'result':output},implementation={'git_commit':'old'})
        manifest=self.write('comparison.json',report)
        (self.settings.warehouse/'new_code.py').write_text('version = 2')
        self.assertEqual(read_published_comparison(self.settings,manifest)['implementation']['git_commit'],'old')
        (self.settings.warehouse/'result.json').write_text('{}')
        with self.assertRaises(ValueError):
            read_published_comparison(self.settings,manifest)

    def test_incomplete_publication_and_overwrite_rejected(self):
        ref=self.write('incomplete.json',dict(kind='backtest_contract_comparison_v1',status='failed',research_ready=False))
        with self.assertRaises(ValueError):
            read_published_comparison(self.settings,ref)
        before=sha256(self.settings.warehouse/'v1.json')
        with self.assertRaises(FileExistsError):
            json_new(self.settings.warehouse/'v1.json',{'new':True})
        self.assertEqual(sha256(self.settings.warehouse/'v1.json'),before)

    def test_new_calculation_has_distinct_id_and_preserves_old_run(self):
        first=new_run_directory(self.settings)
        json_new(first/'result.json',dict(old=True))
        digest=sha256(first/'result.json')
        second=new_run_directory(self.settings)
        self.assertNotEqual(first,second)
        self.assertEqual(sha256(first/'result.json'),digest)
        self.assertFalse((second/'result.json').exists())

    def test_new_selected_identity_reads_same_frozen_core(self):
        days=pd.bdate_range('2025-01-01','2025-01-31')
        keys=pd.DataFrame([(c,d,i) for c,i in [('000001.SZ','old_pick'),('000002.SZ','new_pick')] for d in days],
                          columns=['stock_code','trade_date','security_id'])
        mart_path=self.settings.warehouse/'mart.parquet'
        parquet_new(keys,mart_path)
        mref=self.write('2025-01.json',dict(period='2025-01',acceptance=self.acceptance,
            calendar_hash=fingerprint(days.strftime('%Y%m%d').tolist()),partition=file_reference(self.settings,mart_path),
            labels={'5':{},'10':{},'20':{}}))
        ordinary=keys[['stock_code','trade_date']].assign(open=10.,high=11.,low=9.,close=10.,limit_up=11.,limit_down=9.,
            trade_status_native='0',volume_shares=100000.,amount_cny=1000000.)
        tables=dict(universe=keys[['stock_code','trade_date']].assign(identity_warning=False),daily_prices=ordinary,
            status_daily=keys[['stock_code','trade_date']].assign(is_st=False,is_suspended=False),
            adjusted_close=keys[['stock_code','trade_date']].assign(close_post=30.),
            post_open=keys[['stock_code','trade_date']].assign(open_post=30.,open_post_verified=True))
        base_files=[]
        for name,frame in tables.items():
            path=self.settings.warehouse/(name+'.parquet')
            parquet_new(frame,path)
            base_files.append(dict(table=name,path=path.name,sha256=sha256(path)))
        manifest=self.write('core_manifest.json',dict(research_ready=False,files=base_files))
        quality=self.write('core_quality.json',dict(structural_pass=True,execution_complete=True))
        base=dict(root='.',manifest=manifest,quality=quality)
        opened=self.write('open_quality.json',dict(base_core=base,financial_pass=True,coverage_complete=True))
        selection=self.write('open_selection.json',dict(root='.',base_core=base,quality=opened,manifest=manifest))
        history=dict(_acceptance_ref=self.acceptance,monthly={'2025-01':dict(base_core=base,open_selection=selection)})
        bars,_,_=load_execution_bars(FrozenReader(self.settings),history,[mref],days,{'new_pick'},days[0],days[-1],lambda _:None)
        self.assertEqual(set(bars[days[0]]),{'new_pick'})
        self.assertEqual(bars[days[-1]]['new_pick'].stock_code,'000002.SZ')
        self.assertEqual(bars[days[-1]]['new_pick'].open,10.)


if __name__=='__main__':
    unittest.main()
