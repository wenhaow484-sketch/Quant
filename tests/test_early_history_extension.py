import unittest
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import pandas as pd

from quant_core.early_history import run_stage, stage_jobs
from quant_core.early_history_live import load_live
from quant_core.early_history_acceptance import acceptance, finish_quota_bound_finance
from quant_core.early_history_quota import quota_deadline, run_with_quota, wait_until
from quant_core.early_open import checked_producer, labels_complete, open_window, publish_open_after_writer
from quant_core.cross_month import window_plan
from quant_core.open_returns import window_requirements
from quant_core.early_rules import audit_bands
from quant_core.early_window import publish_window
from quant_core.request_control import BILLING_TIMEZONE, RequestController, RequestPolicy


class EarlyHistoryTest(unittest.TestCase):
    def test_already_loaded_interpreter_cannot_attest_to_changed_source_files(self):
        self.assertEqual(checked_producer()['price_band_policy'],'early-dated-price-band-observation-v2')
        with patch('quant_core.early_open.source_hashes',return_value={'early_open.py':'new checkout'}):
            with self.assertRaisesRegex(ValueError,'restart_early_open_producer'):
                checked_producer()

    def test_jobs_cannot_override_missing_label_seam_or_finance(self):
        plan = dict(history_id='history',fingerprint='pin')
        months = [str(m) for m in pd.period_range('2012-01','2020-12',freq='M')]
        summary = dict(rows=2,valid=1,missing=1,status_counts={'ok_post_open_price_return':1,'entry_suspended':1})
        item = dict(state='COMPLETED',security_days=2,open_mart='quotes',horizons={h:dict(summary) for h in ('5','10','20')})
        labels = dict(plan='pin',complete=True,seam=['proof'],seam_close='close',months={m:deepcopy(item) for m in months})
        financial = dict(history_id='history',history_plan_fingerprint='pin',months=dict.fromkeys(months,'manifest'))
        def check(stage='all',failures=None):
            return acceptance(plan,stage,True,labels,financial,failures or {})
        self.assertTrue(check()['complete'])
        self.assertEqual(check()['label_missing_reasons']['20'],{'entry_suspended':108})
        self.assertFalse(check(failures={'2012-01':'unresolved'})['complete'])
        financial['months'].pop('2012-01')
        self.assertFalse(check()['complete'])
        self.assertTrue(check('joins')['complete'])
        self.assertFalse(check('joins')['finance_complete'])
        labels['complete']=False
        self.assertFalse(check('joins')['complete'])
        labels['complete']=True
        labels['seam']=[]
        self.assertFalse(check('joins')['complete'])
        labels['seam']=['proof']
        labels['months']['2012-01']['horizons'].pop('10')
        self.assertFalse(labels_complete(labels,plan))
        del labels['months']['2012-01']
        self.assertFalse(check('joins')['complete'])

    def test_same_job_resumes_at_shanghai_midnight_without_releasing_financial_stops(self):
        before = datetime(2020,2,29,23,59,58,500000,tzinfo=BILLING_TIMEZONE).timestamp()
        clock=[before]
        settings=SimpleNamespace(state=Path('.'))
        control=RequestController(settings,RequestPolicy(),clock=lambda:clock[0])
        due=control.next_retry_at('client_daily_limit')
        self.assertEqual(due-before,1.5)
        sleeps=[]
        def sleep(seconds):
            sleeps.append(seconds)
            clock[0]+=seconds
        def wait(stamp):
            wait_until(stamp,clock=lambda:clock[0],sleep=sleep)
        plan={'fingerprint':'same'}
        job='month:2018-01'
        calls=[]
        def run():
            calls.append((plan['fingerprint'],job))
            failed=len(calls)==1
            return {'jobs':{job:dict(state='PENDING' if failed else 'COMPLETED',
                    reason='client_daily_limit' if failed else None,payload={})}}
        self.assertEqual(run_with_quota(settings,plan,job,run,True,controller=control,wait=wait)['jobs'][job]['state'],'COMPLETED')
        self.assertEqual(calls,[('same',job)]*2)
        self.assertEqual(sleeps,[1.5])
        stop={'jobs':{job:dict(state='PAUSED',reason='monthly_financial_quality_gate',payload={})}}
        self.assertIs(run_with_quota(settings,plan,job,lambda:stop,True,controller=control,wait=wait),stop)
        self.assertEqual(sleeps,[1.5])
        with patch('quant_core.early_history_quota.recorded_retry',return_value=[
                ('network_or_timeout',datetime.now(BILLING_TIMEZONE).isoformat(),'RETRY')]):
            record=dict(state='PENDING',reason='retry_window',payload={})
            self.assertIsNone(quota_deadline(settings,plan,job,record,control))
        wait(clock[0]+150)
        self.assertEqual(sleeps[-3:],[60.,60.,30.])

    def test_open_target_uses_one_more_session_than_frozen_close_mart(self):
        days = pd.bdate_range('2020-11-01','2021-04-30')
        # February 2021 contains 20 weekdays in this synthetic exchange calendar.
        old = window_plan(days,'2021-01')['required_months']
        full = window_requirements(days,'2021-01')['required_months']
        self.assertEqual(full,old+['2021-03'])
        cores = {m:{'base_core':m} for m in full}
        with (patch('quant_core.early_open.feature_reference',return_value='selected'),
              patch('quant_core.early_open.immutable_report'),
              patch('quant_core.early_open.file_reference',return_value='proof'),
              patch('quant_core.early_open.build_selected_mart',return_value=('frame','quality')) as build,
              patch('quant_core.early_open.publish_cross_month',return_value={'publication_id':'new','quality_report':'q'})):
            selected = open_window(None,'2021-01',days,cores,{'source_versions':old},['edge'])
            self.assertEqual(selected,'selected')
            self.assertEqual(build.call_args.args[1],full)
            build.reset_mock()
            open_window(None,'2021-01',days,cores,{'source_versions':full},['edge'])
            build.assert_not_called()

    def test_live_window_reuses_only_identical_month_selections(self):
        days=pd.bdate_range('2018-01-01','2018-05-31')
        period='2018-03'
        required=window_requirements(days,period)['required_months']
        core={m:dict(coverage_complete=True,base_core='base'+m,open_selection='open'+m,price_plan='price'+m)
              for m in sorted(set(days.strftime('%Y-%m')))}
        saved=dict(period=period,months=required,opened='previous',close_bridges=['old']*(len(required)-1))
        live=dict(open={'plan':'fp','monthly':core},refs={'open':'latest','windows':{period:'archived'}},windows={period:saved})
        previous=deepcopy(core)
        def read(ref):
            if ref=='previous':
                return {'monthly':previous}
            if isinstance(ref,dict):
                return {'fingerprint':'fp'} if 'history_plan' in ref['path'] else {'passed':False}
            return {'calendar_reference':'cal'}
        with (patch('quant_core.early_history_live.load_live',return_value=live),
              patch('quant_core.early_window.PublicationReader',return_value=SimpleNamespace(json=read)),
              patch('quant_core.early_window.combined_calendar',return_value=days),
              patch('quant_core.early_window.verified_edge',side_effect=ValueError('rebuild')) as edge):
            self.assertEqual(publish_window(None,period),'archived')
            edge.assert_not_called()
            previous[required[0]]['open_selection']='other version'
            with self.assertRaisesRegex(ValueError,'rebuild'):
                publish_window(None,period)

    def test_only_shared_writer_contention_can_retry_open_publication(self):
        settings=SimpleNamespace(state=Path('state'))
        contention=FileExistsError(17,'locked',str(settings.state/'writer.lock'))
        with (patch('quant_core.early_open.publish_open_core',side_effect=[contention,'ref']) as publish,
              patch('quant_core.early_open.time.sleep')):
            self.assertEqual(publish_open_after_writer(settings,None,{}),'ref')
            self.assertEqual(publish.call_count,2)
        with patch('quant_core.early_open.publish_open_core',side_effect=FileExistsError(17,'conflict','other')):
            with self.assertRaises(FileExistsError):
                publish_open_after_writer(settings,None,{})

    def test_financial_quality_failures_cannot_be_released_with_quota_failures(self):
        financial={'months':{}}
        state=financial,{'2018-01':'bad','2018-02':'quota'},'version'
        reader=SimpleNamespace(json={'bad':{'reason':'duplicate_raw_statement_ordinals'},
            'quota':{'reason':'financial_request_incomplete_client_daily_limit'}}.__getitem__)
        with (patch('quant_core.early_history_acceptance.current',return_value=state),
              patch('quant_core.early_financial_live.consume_available') as consume):
            self.assertEqual(finish_quota_bound_finance(None,reader,'pin','progress'),state)
            consume.assert_not_called()
        before=dict(reason='financial_request_incomplete_client_daily_limit',at='2020-02-29T15:59:58.500000+00:00')
        complete=({'months':dict.fromkeys(range(108))},{},'finished')
        with (patch('quant_core.early_history_acceptance.current',side_effect=[(financial,{'2018-02':'quota'},'x'),complete]),
              patch('quant_core.early_financial_live.consume_available') as consume,
              patch('quant_core.early_history_acceptance.RequestController')):
            waits=[]
            self.assertEqual(finish_quota_bound_finance(None,SimpleNamespace(json=lambda _:before),'pin','progress',wait=waits.append),complete)
            self.assertEqual(waits,[datetime(2020,3,1,tzinfo=BILLING_TIMEZONE).timestamp()])
            consume.assert_called_once_with(None,'progress')

    def test_seam_precedes_dependent_mart(self):
        tasks = [{'kind':'mart','job_id':'mart:2020-12','period':'2020-12'},
                 {'kind':'mart','job_id':'mart:2021-01','period':'2021-01'},
                 {'kind':'bridge','job_id':'bridge:2020-12:2021-01','period':'2021-01'}]
        self.assertEqual(stage_jobs({'tasks':tasks},'joins'),['bridge:2020-12:2021-01','mart:2020-12'])

    def test_independent_month_survives_financial_stop(self):
        months = ['2018-01','2018-02','2015-01']
        tasks = [dict(kind='month',job_id='month:'+m,period=m) for m in months]
        states = {t['job_id']:dict(state='PENDING',reason=None,payload={}) for t in tasks}
        calls = []
        def fake_run(settings, plan, *, selected_jobs, post_open):
            job, = selected_jobs
            calls.append(job)
            if job=='month:2018-01':
                states[job].update(state='PAUSED',reason='monthly_financial_quality_gate')
            else:
                states[job].update(state='COMPLETED')
            return dict(jobs=states,stopped_reason=states[job]['reason'],global_used=len(calls))
        with (patch('quant_core.early_history.run_history',side_effect=fake_run),
              patch('quant_core.early_history.snapshot'),patch('quant_core.early_history_live.publish_live')):
            result = run_stage(None,dict(tasks=tasks),'2018',None)
        self.assertEqual(calls,['month:2018-01','month:2018-02'])
        self.assertEqual(result['remaining'],{'month:2018-01':'monthly_financial_quality_gate'})

    def test_ordinary_regime_cut_and_unknown_are_explicit(self):
        frame = pd.DataFrame({'trade_date':pd.to_datetime(['2020-08-21','2020-08-24','2020-08-24','2020-08-24']),
            'stock_code':['300001.SZ','300001.SZ','300216.SZ','300002.SZ'],'pre_close':10.,
            'limit_up':[11.,12.,11.,0.],'limit_down':[9.,8.,9.,0.]})
        state = frame[['trade_date','stock_code']].assign(is_st=False,is_suspended=False)
        facts=audit_bands(frame,state)
        counts={(r['regime'],r['state']):r['rows'] for r in facts['counts']}
        self.assertEqual(counts['main_or_pre_reform_gem','matches_standard_formula'],1)
        self.assertEqual(counts['gem_from_20200824','matches_standard_formula'],1)
        self.assertEqual(counts['gem_transition_delisting_exception','state_or_exception_unresolved'],1)
        self.assertEqual(counts['gem_from_20200824','missing_or_zero_band'],1)
        self.assertFalse(facts['trade_execution_admitted'])

    def test_2012_sh_half_tick_and_risk_warning_rules(self):
        prices=pd.DataFrame({'trade_date':pd.to_datetime(['2012-01-04']*3),
            'stock_code':['600001.SH','600002.SH','600003.SH'],
            'pre_close':[10.05,10.05,10.10],'limit_up':[11.06,11.05,10.61],'limit_down':[9.05,9.05,9.60]})
        states=prices[['trade_date','stock_code']].assign(is_st=[False,False,True],is_suspended=False)
        facts=audit_bands(prices,states)
        self.assertEqual({r['state']:r['rows'] for r in facts['counts']},
                         {'matches_standard_formula':2,'outside_standard_formula':1})
        self.assertEqual({r['regime'] for r in facts['counts']},{'sh_2006_rule_before_2013_revision'})
        self.assertFalse(facts['all_individual_exemptions_verified'])

    def test_live_fallback_checks_core_and_plan(self):
        with TemporaryDirectory() as folder:
            records = {'plan':{'fingerprint':'abc'},'open':{'plan':'abc','progress':'p','monthly':{
                '2018-01':{'base_core':'c'}}},'p':{'plan_fingerprint':'abc','months':{
                    '2018-01':{'core_reference':'c'}}}}
            reader = SimpleNamespace(settings=SimpleNamespace(reports=Path(folder)),json=records.__getitem__)
            refs={'plan':'plan','open':'open'}
            self.assertEqual(load_live(reader,refs)['refs']['progress'],'p')
            records['p']['months']['2018-01']['core_reference']='other'
            with self.assertRaisesRegex(ValueError,'Core_mismatch'):
                load_live(reader,refs)
