import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import duckdb
import numpy as np
import pandas as pd

from quant_core.financial_repair_pages import dated_cells,transition_tables,instrument
from quant_core.financial_repair_audit import selected_window
from quant_core.financial_exploration_assessment import weighted_rates,quality_decision
from quant_core.financial_repair_dataset import revised_query
from quant_core.financial_repair_experiment import attach_finance
from quant_core.financial_exploration import PAIR


class RepairPages(unittest.TestCase):
    def test_closed_and_adjusted_opening_are_distinct_and_signed(self):
        pages=['首次执行新租赁准则调整年初财务报表\n合并资产负债表\n单位：千元 币种：人民币\n项目 2020年12月31日 2021年1月1日 调整数',
               '资产总计     100.00     98.00     -2.00']
        v=transition_tables(pages)[0]
        self.assertEqual((float(v['close']),float(v['opening']),v['amount_page']),(100000,98000,2))
        for bad in (pages[0].replace('合并','母公司'),pages[0].replace('千元','美元'),pages[0].replace('2021年1月1日','2020年1月1日')):
            self.assertEqual(transition_tables([bad,pages[1]]),[])
        self.assertFalse(transition_tables([pages[0],pages[1].replace('-2.00','2.00')]))

    def test_old_layout_only_names_closed_period_and_consolidated_flows(self):
        item=dict(quarter='2021q3',symbol='TEST.SH',announced_on='2021-10-28',sha256='s',url='u')
        p=['2021年第三季度报告\n合并利润表\n2021年1—9月\n单位:元 币种:人民币\n项目 2021年前三季度（1-9月） 2020年前三季度（1-9月）',
           '五、净利润     -10.00     20.00\n母公司利润表\n净利润      1.00      2.00']
        self.assertEqual([(v['report_period'],v['amount_cny']) for v in dated_cells(p,item)],[('2021q3',-10),('2020q3',20)])
        self.assertFalse(list(dated_cells([p[0].replace('人民币','港元'),p[1]],item)))
        d='2021年第三季度报告\n合并资产负债表\n单位:元 币种:人民币\n项目 期末余额 期初余额\n资产总计      20.00      22.00'
        self.assertEqual([(v['column'],v['amount_cny']) for v in dated_cells([d],item)],[('current',20)])

    def test_empty_window_requires_complete_scans_including_offerings(self):
        p=dict(arm='reverse',window_start='2021-04-01',window_end='2021-06-30')
        c=dict(entries=[],scans=[dict(start=p['window_start'],end=p['window_end'])])
        self.assertTrue(selected_window(p,[c],[],[]).startswith('C_'))
        self.assertTrue(selected_window(p,[dict(entries=[])],[],[]).startswith('B_'))
        entry=dict(title='甲公司首次公开发行股票招股意向书',announced_on='2021-04-10')
        self.assertTrue(selected_window(p,[c|dict(entries=[entry])],[],[]).startswith('A_'))
        self.assertIsNone(instrument('关于首次公开发行股票招股意向书的提示公告'))
        self.assertNotEqual(instrument('甲：2021年第一季度报告正文'),'formal_issuance')

    def test_old_gate_keeps_unknown_weights(self):
        base=dict.fromkeys(('judgeable','amount_error','material','omitted','timing','missing_field','unknown','unchanged_absent'),False)
        rows=[base|dict(security_id=str(i),weight=1,judgeable=i<79,unknown=i>=79) for i in range(100)]
        arm=weighted_rates(rows)
        gate=dict(min_judgeable_weighted_each_direction=.8,max_confirmed_material_error_upper_95=.05,
                  max_omitted_first_or_changed_upper_95=.05,unresolved_critical_early_value=0,repeat_systematic_issuers=2)
        result=quality_decision(dict(forward=arm,reverse=arm),gate,0,{'proved_common_root':2})
        self.assertIn('forward_insufficient_judgeable',result['reasons'])
        self.assertIn('repeated_proved_common_root',result['reasons'])
        self.assertAlmostEqual(arm['material_identification_bounds'][1],.21)

    def test_cannot_inject_success_for_failed_leaf_evidence(self):
        from quant_core.financial_repair_validation import recompute
        from quant_core.financial_repair_audit import rule_hashes
        from quant_core.financial_exploration import PLAN
        from quant_core.financial_filing_subjects import read
        blank=dict.fromkeys(('judgeable','amount_error','material','omitted','timing','missing_field','unchanged_absent'),False)
        items=[dict(package=blank|dict(package_id=str(i),security_id=str(i),weight=1,unknown=True,
               arm='forward' if i<140 else 'reverse'),special=[]) for i in range(280)]
        gate=read(PLAN)['quality_gate']
        arms={a:weighted_rates([i['package'] for i in items if i['package']['arm']==a]) for a in ('forward','reverse')}
        m=dict(packages=list(range(280)),arms=arms,decision={'status':'eligible_for_frozen_exploration','reasons':[]},
               early=0,dependencies={'rules':rule_hashes()})
        with self.assertRaisesRegex(ValueError,'leaf evidence'):
            recompute(SimpleNamespace(json=items.__getitem__),m,gate)

    def test_all_pairs_and_phases_report_closed_pnl_separately(self):
        from quant_core.financial_repair_experiment import paired_reports
        from quant_core.lake import parquet_new
        with TemporaryDirectory() as d:
            root=Path(d);s=SimpleNamespace(warehouse=root)
            models={};day=pd.Timestamp('2021-04-26')
            for j,name in enumerate(('M0','B','C')):
                p=root/name;p.mkdir()
                frames={
                    'daily_metrics':pd.DataFrame([dict(model=name,stage='diagnostic',trade_date=day,
                        decision_year=2021,environment='calm',rank_ic=.01*j,q1_return=.02*j)]),
                    'phase_metrics':pd.DataFrame(dict(phase=range(21),total_return=np.arange(21)*j*.001)),
                    'selections':pd.DataFrame([dict(model=name,stage='diagnostic',trade_date=day,security_id='x')]),
                    'trade_attribution':pd.DataFrame(dict(phase=[0,0],security_id=['x','y'],signal_date=[day,day],
                        sale_date=[day+pd.Timedelta(days=21),pd.NaT],net_pnl=[float(j),-1000*j])),
                    'predictions_2021-04':pd.DataFrame(dict(stock_code=['a','b'],security_id=['x','y'],trade_date=[day,day],
                        stage=['diagnostic']*2,score=[j*.01,-j*.01]))}
                outputs={}
                for k,df in frames.items():
                    f=p/(k+'.parquet');parquet_new(df,f);outputs[k+'.parquet']=str(f)
                models['A' if name=='M0' else name]=dict(model_name=name,outputs=outputs,
                    **dict.fromkeys(('sample_hashes','sample_counts','backtest_dates','backtest_contract','versions'),'same'))
            out=root/'report';out.mkdir()
            refs=paired_reports(s,SimpleNamespace(json=lambda k:models[k],file=Path),dict(A='A',B='B',C='C'),out)
            with duckdb.connect() as con:
                for pair in ('B-minus-A','C-minus-A','B-minus-C'):
                    self.assertEqual(len(con.read_parquet(str(root/refs[pair+'_phases']['path'])).df()),21)
                    lots=con.read_parquet(str(root/refs[pair+'_contributions']['path'])).df()
                    self.assertEqual(lots.security_id.tolist(),['x'])
                    self.assertEqual(set(con.read_parquet(str(root/refs[pair+'_impact_both_signs']['path'])).df().impact_sign),{1,-1})


class RepairTimeline(unittest.TestCase):
    def test_adjusted_opening_isolated_true_restatement_later_same_day_conflict(self):
        with duckdb.connect() as con:
            con.execute("""CREATE TABLE original(security_id VARCHAR,report_period VARCHAR,field VARCHAR,day DATE,native_value DOUBLE,
                supplier_flags INTEGER[],same_day_conflict BOOL,balance_ok BOOL,bad_date BOOL,strict_status VARCHAR,
                strict_action VARCHAR,strict_value DOUBLE,field_guard VARCHAR)""")
            con.execute('CREATE TABLE findings(security_id VARCHAR,report_period VARCHAR,field VARCHAR,day DATE,root VARCHAR,amount DOUBLE)')
            def insert(day,amount,flag,status=None,conflict=False):
                con.execute("INSERT INTO original VALUES ('old-delisted','2020q4','total_assets',?,?,?, ?,true,false,?,NULL,?,NULL)",
                    [day,amount,[flag],conflict,status,amount if status=='valid' else None])
            insert('2021-03-23',100,0);insert('2021-04-23',103,1)
            def read_before(cut):
                return con.execute('SELECT day,native_value,effective_guard FROM ('+revised_query()+') WHERE day<? ORDER BY day',[cut]).fetchall()
            self.assertFalse(read_before('2021-03-23'))
            old=read_before('2021-04-24')
            self.assertEqual([r[2] for r in old],[None,'comparative_close_basis_unresolved'])
            insert('2021-05-13',97,1,'valid')
            insert('2021-06-25',96,1,None,True)
            self.assertEqual(read_before('2021-04-24'),old)
            actual=read_before('2022-01-01')
            self.assertIsNone(actual[2][2])
            self.assertEqual(actual[2][1],97)
            self.assertTrue(actual[3][2])

    def test_document_hold_releases_only_on_recovered_closing_value(self):
        with duckdb.connect() as con:
            con.execute("""CREATE TABLE original AS SELECT 'x' AS security_id,'2018q4' AS report_period,'total_assets' AS field,
                day::DATE AS day, v::DOUBLE AS native_value,[0] AS supplier_flags,false AS same_day_conflict,true AS balance_ok,
                false AS bad_date,NULL::VARCHAR AS strict_status,NULL::VARCHAR AS strict_action,NULL::DOUBLE AS strict_value,
                'sample_field_discrepancy' AS field_guard FROM (VALUES('2019-04-25',120),('2019-05-02',120),('2019-06-05',110)) x(day,v)""")
            con.execute("""CREATE TABLE findings AS SELECT 'x' AS security_id,'2018q4' AS report_period,'total_assets' AS field,
                DATE '2019-04-25' AS day,'opening_as_close' AS root,110.0 AS amount""")
            self.assertEqual([r[0] for r in con.execute('SELECT effective_guard FROM ('+revised_query()+') ORDER BY day').fetchall()],
                ['documented_opening_as_close','documented_period_close_unresolved',''])

    def test_candidates_missing_indicators_and_feature_whitelist(self):
        base=pd.DataFrame({'security_id':['old','a'],'stock_code':['X','Y'],'trade_date':pd.to_datetime(['2020-04-01']*2),
            'feature_available_at':pd.to_datetime(['2020-04-01T15:01:00+08:00']*2),'mom_5':[1.,2.],'mom_10':[1.,2.],'mom_20':[1.,2.]})
        fin=base[['security_id','stock_code','trade_date','feature_available_at']].copy()
        fin['supplier_profit']=[np.nan,2.];fin['supplier_cash']=[1.,np.nan]
        fin['today_verified']=True
        b=attach_finance(base,fin.iloc[::-1],'B',False);c=attach_finance(base,fin,'C',False)
        self.assertEqual(b.security_id.tolist(),['old','a'])
        self.assertTrue(np.isnan(b[PAIR[0]][0]));self.assertNotIn('today_verified',b)
        self.assertEqual(c.profit_available.tolist(),[0,1]);self.assertNotIn(PAIR[0],c)
        with self.assertRaises(ValueError):
            attach_finance(base,fin.iloc[:1],'A',False)

    def test_model_save_reload_with_nan_outside_real_gate(self):
        import xgboost as xgb
        from quant_core.experiment_plan import load_plan,ModelSpec,BASE_FEATURES
        from quant_core.experiment_runner import fit_named_model
        from quant_core.config import PROJECT_ROOT
        plan=load_plan(PROJECT_ROOT/'config/price_volume_experiment_v1.json')
        spec=ModelSpec('B',BASE_FEATURES+PAIR)
        x=np.arange(500,dtype='float32').reshape(100,5);x[::3,-1]=np.nan
        y=np.linspace(-.25,.25,len(x),dtype='float32')
        model,_,blob,_=fit_named_model(plan,spec,x,y)
        with TemporaryDirectory() as d:
            path=Path(d)/'test.ubj';path.write_bytes(blob)
            loaded=xgb.Booster();loaded.load_model(str(path))
            self.assertEqual(loaded.feature_names,list(spec.feature_names))
            np.testing.assert_array_equal(model.inplace_predict(x),loaded.inplace_predict(x))

    def test_blocked_entry_does_not_construct_training_inputs_and_reuses_receipt(self):
        from quant_core.financial_repair_experiment import run_release
        from quant_core.financial_filing_subjects import read
        from quant_core.financial_repair_audit import BASE
        from quant_core.lake import sha256
        from quant_core.config import PROJECT_ROOT
        with TemporaryDirectory() as d:
            root=Path(d);stub=root/'release.json';stub.write_text('{}')
            frame=root/'frame.json'
            import json
            frame.write_text(json.dumps({'dependencies':{'model_plan':sha256(PROJECT_ROOT/'config/price_volume_experiment_v1.json')}}))
            reader=SimpleNamespace(file=lambda ref:frame)
            with patch('quant_core.financial_repair_experiment.RELEASE',stub),patch(
                    'quant_core.financial_repair_experiment.verify_release',return_value=(
                        {'acceptance':{},'dataset':{}},reader,{},['holdout:below_gate'])),patch(
                    'quant_core.experiment_inputs.ExperimentInputs',side_effect=AssertionError('blocked run read labels')):
                s=SimpleNamespace(reports=root)
                first=run_release(s);self.assertEqual(first['portfolio'],'not_run')
                self.assertEqual(run_release(s),first)
