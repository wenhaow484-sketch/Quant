from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import json
import platform
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from quant_core.experiment_plan import ExperimentPlan, load_plan
from quant_core.experiment_schedule import resolve_schedule, supervised_at, model_index_for_decisions, validate_fixed_quarterly_study
from quant_core.experiment_runner import fit_named_model, run_continuous_portfolio
from quant_core.experiment_samples import named_matrix
from quant_core.scheduled_compare import paired_day_difference, validate_output_size_revision, comparison_source_revision
from quant_core.top4_portfolio import simulate
from test_backtest_contract import bar

ROOT = Path(__file__).resolve().parents[1]


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        value = load_plan(ROOT/'config/quarterly_experiment_v1.json').record()
        value['dates'].update(signal_end='2025-04-30',data_end='2025-04-30',diagnostic_end='2025-05-01T00:00:00+08:00')
        self.plan = ExperimentPlan.from_record(value)
        self.calendar = pd.bdate_range('2024-12-30','2025-04-30').difference(pd.to_datetime(['2025-01-01']))
        self.schedule = resolve_schedule(self.plan,self.calendar,self.calendar)

    def test_schema1_hash_and_schema2_strict_rejection(self):
        self.assertEqual(load_plan(ROOT/'config/price_volume_experiment_v1.json').plan_hash,
            'ebc244a83f581230ed748f1f736ab98f3eb42508300275b1a4cefae96b016250')
        for key,value in [('policies',['static','monthly']),('maturity','signal_date_only'),('account_policy','reset_quarterly')]:
            v=self.plan.record();v['training_schedule'][key]=value
            with self.assertRaises(ValueError):ExperimentPlan.from_record(v)
        v=self.plan.record();v['training_schedule']['unknown']=True
        with self.assertRaises(ValueError):ExperimentPlan.from_record(v)

    def test_market_entry_quarter_uses_previous_quarter_signal(self):
        first,second=self.schedule
        self.assertEqual(first['signal_date'],'2024-12-31')
        self.assertEqual(second['signal_date'],'2025-03-31')
        self.assertEqual(second['fit_cutoff'],'2025-03-31T15:01:00+08:00')
        self.assertFalse(second['complete_quarter'])
        d=pd.Series(pd.to_datetime(['2025-03-31T09:30:00+08:00','2025-04-01T09:30:00+08:00']))
        self.assertEqual(model_index_for_decisions(d,self.schedule,'expanding_quarterly').tolist(),[0,1])
        self.assertEqual(model_index_for_decisions(d,self.schedule,'static').tolist(),[0,0])

    def test_exact_maturity_cutoff_and_future_labels_do_not_enter_fit(self):
        n=360
        frame=pd.DataFrame(dict(mom_5=np.linspace(-1,1,n),mom_10=np.linspace(.5,2,n),mom_20=np.arange(n)%5,
            realized_vol_20=np.linspace(.1,.8,n),label_open_post_20=np.linspace(-.1,.2,n),
            scorable=True,earliest_decision_at=pd.Timestamp('2024-11-01T09:30:00+08:00'),
            feature_available_at=pd.Timestamp('2024-10-31T15:01:00+08:00'),label_open_post_valid_20=True,
            label_open_post_available_at_20=pd.Timestamp('2024-12-30T15:01:00+08:00')))
        frame.loc[300:,'label_open_post_available_at_20']=pd.Timestamp(self.schedule[0]['fit_cutoff'])
        before=supervised_at(frame,self.plan.dates['train_start'],self.schedule[0]['fit_cutoff'])
        self.assertEqual(int(before.sum()),300)
        changed=frame.copy();changed.loc[~before,'label_open_post_20']=1000
        after=supervised_at(changed,self.plan.dates['train_start'],self.schedule[0]['fit_cutoff'])
        pd.testing.assert_series_equal(before,after)
        spec=self.plan.models[1]
        x,y=named_matrix(frame.loc[before],spec,'label_open_post_20')
        xx,yy=named_matrix(changed.loc[after],spec,'label_open_post_20')
        a,_,raw,_=fit_named_model(self.plan,spec,x,y)
        b,_,other,_=fit_named_model(self.plan,spec,xx,yy)
        self.assertEqual(raw,other)
        np.testing.assert_array_equal(a.inplace_predict(x),b.inplace_predict(x))

    def test_missing_new_feature_does_not_change_supervised_membership(self):
        row=dict(scorable=True,earliest_decision_at=pd.Timestamp('2024-10-02T09:30:00+08:00'),
            feature_available_at=pd.Timestamp('2024-09-30T15:01:00+08:00'),label_open_post_valid_20=True,
            label_open_post_20=.1,label_open_post_available_at_20=pd.Timestamp('2024-11-01T15:01:00+08:00'))
        f=pd.DataFrame([row,row]).assign(realized_vol_20=[.5,np.nan])
        self.assertEqual(supervised_at(f,self.plan.dates['train_start'],self.schedule[0]['fit_cutoff']).tolist(),[True,True])

    def test_no_update_schedule_equals_static_and_overlap_or_gap_rejected(self):
        value=self.plan.record();value['dates'].update(signal_end='2025-03-31',data_end='2025-03-31',diagnostic_end='2025-04-01T00:00:00+08:00')
        plan=ExperimentPlan.from_record(value);cal=self.calendar[self.calendar<='2025-03-31']
        schedule=resolve_schedule(plan,cal,cal)
        decisions=pd.Series(pd.to_datetime(['2025-01-02T09:30:00+08:00','2025-03-31T09:30:00+08:00']))
        pd.testing.assert_series_equal(model_index_for_decisions(decisions,schedule,'static'),model_index_for_decisions(decisions,schedule,'expanding_quarterly'))
        with self.assertRaises(ValueError):model_index_for_decisions(decisions,schedule+schedule,'static')
        bad=pd.Series(pd.to_datetime(['2024-12-31T09:30:00+08:00']))
        with self.assertRaises(ValueError):model_index_for_decisions(bad,schedule,'static')

    def test_fixed_study_guard_is_separate_from_legal_generic_config(self):
        baseline=dict(spec={'model_parameters':self.plan.training['parameters']},num_boost_round=self.plan.training['rounds'])
        validate_fixed_quarterly_study(self.plan,baseline)
        value=self.plan.record();value['training']['parameters']['max_depth']=4
        valid_generic=ExperimentPlan.from_record(value)
        with self.assertRaises(ValueError):validate_fixed_quarterly_study(valid_generic,baseline)

    def test_pairing_refuses_silent_candidate_or_date_changes(self):
        days=pd.to_datetime(['2025-01-02','2025-01-03'])
        f=pd.DataFrame(dict(model=['a','a','b','b'],trade_date=list(days)*2,entry_date=list(days)*2,
            candidates=[10]*4,labels_observed=[9]*4,ic=[.1,.2,.0,.1],rank_ic=[.2,.3,.1,.2],top4_return=[.01]*4))
        self.assertEqual(len(paired_day_difference(f,'a','b')),2)
        f.loc[3,'candidates']=9
        with self.assertRaises(ValueError):paired_day_difference(f,'a','b')

    def test_failed_fit_has_failure_record_and_no_success_manifest(self):
        import duckdb
        import scipy
        import xgboost
        from quant_core.scheduled_runner import run_scheduled
        versions=dict(python=platform.python_version(),numpy=np.__version__,pandas=pd.__version__,
            duckdb=duckdb.__version__,xgboost=xgboost.__version__,scipy=scipy.__version__)
        ref=dict(path='synthetic-feature.json',sha256='0'*64)
        audit=dict(kind='price_volume_training_feature_audit_v1',status='complete',plan_hash=self.plan.plan_hash,features=[ref])
        def read(value):return {'registration':{'resolved_schedule':'schedule'},'schedule':self.schedule,'audit':audit}[value]
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);old=root/'old-result.txt';old.write_text('preserved')
            bundle=SimpleNamespace(plan=self.plan,baseline=dict(versions=versions,
                spec={'model_parameters':self.plan.training['parameters']},num_boost_round=self.plan.training['rounds']),
                calendar=self.calendar,data_days=self.calendar,selected_periods=['2024-12'],
                reader=SimpleNamespace(json=read),settings=SimpleNamespace(warehouse=root))
            with patch('quant_core.scheduled_runner.feature_partition',return_value=(ref,{})), \
                 patch('quant_core.scheduled_runner.read_experiment'),patch('quant_core.scheduled_runner.read_reference'), \
                 patch('quant_core.scheduled_runner.implementation_record',return_value={'files_sha256':{}}), \
                 patch('quant_core.scheduled_runner.prepare_fit',side_effect=RuntimeError('injected fit failure')):
                with self.assertRaisesRegex(RuntimeError,'injected'):
                    run_scheduled(bundle,'registration','audit',progress=lambda _:None)
            self.assertFalse(list(root.rglob('experiment.json')))
            failures=list(root.rglob('failure.json'));self.assertEqual(len(failures),1)
            self.assertEqual(json.loads(failures[0].read_text())['status'],'failed_not_published')
            self.assertEqual(old.read_text(),'preserved')

    def test_publication_revision_cannot_change_financial_computation(self):
        original="""def compare_scheduled(bundle, registration, references, *, peak_memory=lambda: None):
    if implementation['files_sha256'] != source['implementation']['files_sha256']:
        raise ValueError('比较代码与本轮执行版本不同，须明确修订而非静默重算')
    statistic = sum(values)
    report = dict(output_bytes=sum((bundle.settings.warehouse[r['path']]).stat().st_size for r in outputs.values()))
    return report
"""
        current=original.replace('peak_memory=lambda: None):','peak_memory=lambda: None, publication_revision=None):')
        current=current.replace("    if implementation['files_sha256'] != source['implementation']['files_sha256']:\n"
            "        raise ValueError('比较代码与本轮执行版本不同，须明确修订而非静默重算')",
            '    revision_record = comparison_source_revision(bundle, source, implementation, publication_revision)')
        current=current.replace("bundle.settings.warehouse[r['path']]","bundle.settings.warehouse/r['path']")
        current=current.replace('    return report',"    report['publication_revision'] = revision_record\n    return report")
        validate_output_size_revision(original,current)
        with self.assertRaises(ValueError):validate_output_size_revision(original,current.replace('sum(values)','max(values)'))
        before=dict(files_sha256={'scheduled_compare.py':'old','scheduled_runner.py':'same'})
        after=dict(files_sha256={'scheduled_compare.py':'new','scheduled_runner.py':'changed'})
        with self.assertRaises(ValueError):comparison_source_revision(None,{'implementation':before},after,'output_size_path_fix_v1')
        after['files_sha256']['scheduled_runner.py']='same'
        with self.assertRaises(ValueError):comparison_source_revision(None,{'implementation':before},after,None)

    def test_continuous_account_keeps_delayed_exit_cash_fees_and_global_phases(self):
        days=pd.bdate_range('2025-03-03',periods=65);prior=pd.Timestamp('2025-02-28')
        calendar=pd.DatetimeIndex([prior,*days])
        # 3月3日开仓，3月31日起到期但停牌；跨季度存续，4月2日才能卖出。
        bars={d:{'a':bar(stock_code='000001.SZ',is_suspended=(days[20]<=d<=days[21])),
                 'b':bar(stock_code='000002.SZ')} for d in calendar}
        picks=[]
        for day in calendar[:-1]:
            identity='a' if day<pd.Timestamp('2025-03-31') else 'b'
            picks.append(dict(trade_date=day,security_id=identity,stock_code='000001.SZ' if identity=='a' else '000002.SZ',rank=1))
        value=self.plan.record();value['dates'].update(diagnostic_start='2025-03-03T00:00:00+08:00',
            diagnostic_end='2025-06-01T00:00:00+08:00',data_end=str(days[-1].date()),signal_end=str(days[-1].date()))
        plan=ExperimentPlan.from_record(value)
        bundle=SimpleNamespace(plan=plan,calendar=calendar,reader=SimpleNamespace(json=lambda _: {'facts':[]}),
            history={},baseline={'partitions':[]},comparison={'facts':{}})
        saved={}
        with patch('quant_core.experiment_runner.load_execution_bars',return_value=(bars,{},[])), \
             patch('quant_core.experiment_runner.simulate',wraps=simulate) as calls:
            run_continuous_portfolio(bundle,'scheduled',pd.DataFrame(picks),lambda k,v:saved.update({k:v}),progress=lambda _:None)
        self.assertEqual(calls.call_count,21)
        for call in calls.call_args_list:
            pd.testing.assert_index_equal(call.args[0],days)
        orders=saved['orders'].loc[lambda f:f.phase.eq(0)]
        self.assertEqual(orders.loc[orders.side.eq('buy'),'date'].tolist(),[days[0],days[21],days[42]])
        sell=orders.loc[orders.side.eq('sell')&orders.security_id.eq('a')&orders.status.eq('simulated')]
        self.assertEqual(sell.date.tolist(),[days[22]])
        holds=saved['holdings'];self.assertTrue(((holds.phase==0)&(holds.date==days[21])&(holds.security_id=='a')).any())
        nav=saved['nav'].loc[lambda f:f.phase.eq(0)]
        self.assertAlmostEqual(nav.equity.iloc[-1],plan.backtest.initial_cash-orders.fee.sum()-orders.slippage.sum(),places=6)
        self.assertLess(nav.equity.iloc[21],plan.backtest.initial_cash)


if __name__ == '__main__':
    unittest.main()
