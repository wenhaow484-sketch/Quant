from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import duckdb
import numpy as np
import pandas as pd

from quant_core.experiment_plan import ExperimentPlan, ModelSpec, load_plan
from quant_core.experiment_evaluation import evaluate_prediction_day
from quant_core.experiment_inputs import read_experiment
from quant_core.experiment_runner import assert_m0_portfolio
from quant_core.experiment_samples import named_matrix, classify_samples, attach_features
from quant_core.lake import json_new, parquet_new, sha256
from quant_core.price_volume_features import feature_context, prepare_factor_table
from quant_core.replay_inputs import FrozenReader

PLAN_PATH = Path(__file__).resolve().parents[1]/'config/price_volume_experiment_v1.json'


class ExperimentConfigurationTests(unittest.TestCase):
    def test_explicit_three_four_five_features_and_legal_shorter_range(self):
        plan = load_plan(PLAN_PATH)
        self.assertEqual([len(m.feature_names) for m in plan.models],[3,4,4,5])
        value = plan.record()
        value['dates']['signal_start']='2022-01-04'
        value['training']['baseline_check']='reference_only_changed_design'
        self.assertEqual(ExperimentPlan.from_record(value).dates['signal_start'],'2022-01-04')

    def test_unknown_fields_and_unsupported_financial_rules_rejected(self):
        original = load_plan(PLAN_PATH).record()
        changes=[('unknown',True),('phases',[0]),('schema_version',True)]
        for key,value in changes:
            record=deepcopy(original);record[key]=value
            with self.subTest(key=key),self.assertRaises(ValueError): ExperimentPlan.from_record(record)
        for field,value in [('volume_policy','legacy_daily_veto'),('tie_policy','legacy_code'),('max_positions',5)]:
            record=deepcopy(original);record['backtest'][field]=value
            with self.subTest(field=field),self.assertRaises(ValueError): ExperimentPlan.from_record(record)
        record=deepcopy(original);del record['training']['parameters']['seed']
        with self.assertRaises(ValueError): ExperimentPlan.from_record(record)
        for section,field,value in [('features','unknown',1),('evaluation','quintiles',5.0)]:
            record=deepcopy(original);record[section][field]=value
            with self.subTest(section=section),self.assertRaises(ValueError): ExperimentPlan.from_record(record)
        record=deepcopy(original);record['features']['definitions']['realized_vol_20']['ddof']=True
        with self.assertRaises(ValueError): ExperimentPlan.from_record(record)

    def test_nan_is_native_missing_and_model_roundtrip_exact(self):
        try:
            import xgboost as xgb
        except ImportError:
            self.skipTest('需要已记录的隔离研究依赖XGBoost')
        # 缺失值与真实0具有不同目标；必须保留NaN并可重载精确复现。
        values=np.tile(np.array([[np.nan],[0.],[1.]],dtype=np.float32),(32,1))
        target=np.tile(np.array([5.,0.,1.],dtype=np.float32),32)
        matrix=xgb.QuantileDMatrix(values,label=target,feature_names=['amount_ratio_5_20'],nthread=1,max_bin=16,missing=np.nan)
        params=dict(objective='reg:squarederror',tree_method='hist',max_depth=2,nthread=1,max_bin=16,seed=3)
        model=xgb.train(params,matrix,num_boost_round=20)
        prediction=model.inplace_predict(values)
        self.assertGreater(float(prediction[0]-prediction[1]),4)
        loaded=xgb.Booster();loaded.load_model(model.save_raw(raw_format='ubj'))
        np.testing.assert_array_equal(prediction,loaded.inplace_predict(values))

    def test_publication_rejects_failed_partial_and_corrupted_outputs(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);settings=SimpleNamespace(warehouse=root,data_root=root)
            plan=load_plan(PLAN_PATH)
            report=dict(kind='price_volume_experiment_v1',schema_version=1,status='failed',research_ready=False,
                configuration=plan.record(),plan_hash=plan.plan_hash,protection={'inputs':[]},outputs={})
            manifest=root/'failed.json';json_new(manifest,report)
            with self.assertRaises(ValueError): read_experiment(settings,dict(path=manifest.name,sha256=sha256(manifest)))
            with self.assertRaises(FileNotFoundError): read_experiment(settings,dict(path='partial.json',sha256='0'*64))
            data=root/'output.txt';data.write_text('original',encoding='utf-8')
            report['status']='complete';report['outputs']={'output.txt':dict(path=data.name,sha256=sha256(data))}
            manifest=root/'complete.json';json_new(manifest,report)
            ref=dict(path=manifest.name,sha256=sha256(manifest))
            self.assertEqual(read_experiment(settings,ref)['status'],'complete')
            data.write_text('changed',encoding='utf-8')
            with self.assertRaises(ValueError): read_experiment(settings,ref)

    def test_rank_ic_uses_raw_average_ties_and_full_pool(self):
        plan=load_plan(PLAN_PATH)
        day=pd.Timestamp('2025-01-02')
        frame=pd.DataFrame(dict(stock_code=[f'{i:06d}.SH' for i in range(7)],security_id=[str(i) for i in range(7)],
            trade_date=day,stage='diagnostic',score=[2.,2.,2.,2.,2.,1.,0.],mom_20=0.,
            observed=True,label_open_post_20=[.8,.1,.4,-.2,.3,0.,.5],label_open_post_status_20='valid',
            sample_reason='supervised',label_open_post_entry_date=day+pd.Timedelta(days=1),
            earliest_decision_at=(day+pd.Timedelta(days=1)).tz_localize('Asia/Shanghai')))
        result,audit,picks,_,_=evaluate_prediction_day(frame,'M0',plan.backtest)
        expected=frame.score.rank(method='average').corr(frame.label_open_post_20.rank(method='average'))
        self.assertAlmostEqual(result['rank_ic'],expected)
        self.assertTrue(audit['boundary_tie_crosses']);self.assertEqual(audit['boundary_slots'],4)
        frame['observed']=False;frame['label_open_post_20']=np.nan;frame['sample_reason']='label_missing'
        after=evaluate_prediction_day(frame,'M0',plan.backtest)
        pd.testing.assert_frame_equal(picks,after[2])
        self.assertEqual(after[0]['candidates'],7)

    def test_feature_join_never_drops_missing_and_rejects_incomplete_keys(self):
        day=pd.Timestamp('2025-01-02')
        base=pd.DataFrame(dict(stock_code=['a','b'],security_id=['a','b'],trade_date=day,
            earliest_decision_at=(day+pd.Timedelta(days=1)).tz_localize('Asia/Shanghai')))
        extra=base.drop(columns='earliest_decision_at').assign(realized_vol_20=np.nan,amount_ratio_5_20=np.nan,
            realized_vol_20_status='insufficient_history',amount_ratio_5_20_status='suspended_window',
            feature_available_at=(day+pd.Timedelta(hours=15,minutes=1)).tz_localize('Asia/Shanghai'))
        self.assertEqual(len(attach_features(base,extra)),2)
        with self.assertRaises(ValueError): attach_features(base,extra.iloc[:1])

    def test_m0_c_all_null_union_column_only_and_financial_mismatch_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);settings=SimpleNamespace(warehouse=root,data_root=root)
            basic=dict(strategy=['M0'],phase=[0],date=[pd.Timestamp('2025-01-02')])
            frames=[pd.DataFrame(dict(**basic,equity=[1e6])),
                pd.DataFrame(dict(**basic,side=['buy'],security_id=['a'],gross=[100.])),
                pd.DataFrame(dict(**basic,security_id=['a'],value=[100.]))]
            outputs={}
            for name,frame in zip(('nav','orders','holdings'),frames):
                old=frame.assign(strategy='xgb',group='C')
                if name=='orders': old['day_volume']=np.nan
                path=root/(name+'.parquet');parquet_new(old,path)
                outputs[path.name]=dict(path=path.name,sha256=sha256(path))
            bundle=SimpleNamespace(comparison={'outputs':outputs},reader=FrozenReader(settings))
            assert_m0_portfolio(bundle,frames)
            frames[0].loc[0,'equity']+=1
            with self.assertRaises(AssertionError): assert_m0_portfolio(bundle,frames)
            frames[0].loc[0,'equity']-=1
            path=root/'nonempty_volume.parquet'
            parquet_new(frames[1].assign(strategy='xgb',group='C',day_volume=10.),path)
            outputs['orders.parquet']=dict(path=path.name,sha256=sha256(path))
            with self.assertRaises(ValueError): assert_m0_portfolio(bundle,frames)

    def test_named_matrix_does_not_depend_on_dataframe_column_positions(self):
        frame=pd.DataFrame(dict(label_open_post_20=[.1,.2],mom_20=[2.,3.],noise=[99,88],mom_5=[0.,1.],
                                realized_vol_20=[np.nan,.4],mom_10=[1.,2.],amount_ratio_5_20=[.3,np.nan]))
        for spec in load_plan(PLAN_PATH).models:
            x,y=named_matrix(frame,spec,'label_open_post_20')
            np.testing.assert_array_equal(x,frame[list(spec.feature_names)].to_numpy(dtype=np.float32))
            np.testing.assert_array_equal(y,np.array([.1,.2],dtype=np.float32))
            self.assertEqual(x.dtype,np.float32)
        for value in [np.inf,-np.inf]:
            frame.loc[0,'realized_vol_20']=value
            with self.assertRaises(ValueError): named_matrix(frame,load_plan(PLAN_PATH).model('M1'))

    def test_new_missing_and_future_labels_do_not_change_base_pool(self):
        plan=load_plan(PLAN_PATH)
        days=pd.to_datetime(['2023-12-28','2024-01-02','2025-01-02'])
        entry=days.tz_localize('Asia/Shanghai')+pd.Timedelta(hours=9,minutes=30)
        frame=pd.DataFrame(dict(trade_date=days-pd.Timedelta(days=1),earliest_decision_at=entry,
            feature_available_at=entry-pd.Timedelta(hours=18),entry_candidate=True,features_valid=True,
            mom_5=.1,mom_10=.2,mom_20=.3,realized_vol_20=np.nan,amount_ratio_5_20=np.nan,
            label_open_post_20=[.1,.2,.3],label_open_post_valid_20=True,
            label_open_post_available_at_20=pd.to_datetime(['2024-01-01','2024-02-01','2025-02-01']).tz_localize('Asia/Shanghai')))
        before=classify_samples(frame,plan)
        self.assertEqual(before.sample_reason.iloc[0],'immature_at_cutoff')
        frame['label_open_post_20']=np.nan;frame['label_open_post_valid_20']=False
        after=classify_samples(frame,plan)
        self.assertEqual(before.scorable.tolist(),after.scorable.tolist())
        self.assertTrue(after.scorable.all())
        self.assertFalse(after.observed.any())


class PriceVolumeFeatureTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.days=pd.bdate_range('2023-12-12',periods=32).delete(4)
        self.keys=pd.DataFrame(dict(stock_code=['old']*16+['new']*15,trade_date=self.days))
        self.tables=dict(mart=self.keys.assign(security_id='stable'),
            daily_prices=self.keys.assign(trade_status_native='0',units_verified=True,amount_cny=np.arange(1.,32.)),
            adjusted_close=self.keys.assign(close_post=100+np.arange(31.)**1.5),
            status_daily=self.keys.assign(is_suspended=False))
        self.serial=0

    def calculate(self):
        self.serial+=1;sources={}
        for name,frame in self.tables.items():
            path=self.root/(str(self.serial)+name+'.parquet');parquet_new(frame,path);sources[name]=[str(path)]
        with duckdb.connect() as con:
            prepare_factor_table(con,sources,self.days)
            return con.execute('SELECT * FROM factors ORDER BY trade_date').df()

    def test_exact_21_price_and_disjoint_25_amount_endpoints(self):
        result=self.calculate()
        prices=self.tables['adjusted_close'].close_post.to_numpy()
        self.assertTrue(result.realized_vol_20.iloc[:20].isna().all())
        self.assertAlmostEqual(result.realized_vol_20.iloc[20],np.std(prices[1:21]/prices[:20]-1,ddof=1)*np.sqrt(252))
        self.assertTrue(result.amount_ratio_5_20.iloc[:24].isna().all())
        self.assertAlmostEqual(result.amount_ratio_5_20.iloc[24],np.log(np.mean(np.arange(21,26))/np.mean(np.arange(1,21))))
        self.assertEqual(result.security_id.nunique(),1)

    def test_future_prices_amount_and_input_shuffle_leave_past_unchanged(self):
        before=self.calculate()
        self.tables['adjusted_close'].loc[27:,'close_post']=1.
        self.tables['daily_prices'].loc[27:,'amount_cny']=99999.
        self.tables={k:v.sample(frac=1,random_state=3) for k,v in self.tables.items()}
        after=self.calculate()
        pd.testing.assert_frame_equal(before.iloc[:27],after.iloc[:27])

    def test_suspension_invalid_amount_and_missing_prices_keep_rows(self):
        self.tables['status_daily'].loc[10,'is_suspended']=True
        result=self.calculate()
        self.assertTrue(pd.isna(result.realized_vol_20.iloc[24]))
        self.assertEqual(result.amount_ratio_5_20_status.iloc[24],'suspended_window')
        self.tables['status_daily']['is_suspended']=False
        self.tables['daily_prices'].loc[10,'amount_cny']=0.
        result=self.calculate()
        self.assertEqual(result.amount_ratio_5_20_status.iloc[24],'invalid_amount_window')
        self.assertTrue(pd.notna(result.realized_vol_20.iloc[24]))
        self.tables['adjusted_close']=self.tables['adjusted_close'].drop(index=10)
        result=self.calculate()
        self.assertEqual(len(result),len(self.days))
        self.assertTrue(pd.isna(result.realized_vol_20.iloc[24]))

    def test_sparse_individual_rows_cannot_replace_market_days(self):
        self.tables={k:v.drop(index=10) for k,v in self.tables.items()}
        result=self.calculate()
        row=result.loc[result.trade_date.eq(self.days[25])].iloc[0]
        self.assertEqual(row.amount_ratio_5_20_status,'nonconsecutive_market_days')
        self.assertEqual(row.realized_vol_20_status,'nonconsecutive_market_days')

    def test_context_uses_calendar_and_reports_left_boundary(self):
        context=feature_context(self.days,'2024-01',['2023-12','2024-01'])
        self.assertEqual(context['periods'],['2023-12','2024-01'])
        self.assertGreater(context['missing_calendar_prefix'],0)


if __name__=='__main__': unittest.main()
