"""Synthetic contract tests: never use mock success as real financial acceptance."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from quant_core.factor_registry import FACTOR_IDS, factor_record
from quant_core.factor_diagnostics import (evaluate_factor_day, make_request, read_diagnostic,
                                         run_diagnostic, summarize, validate_request)
from quant_core.experiment_plan import FEATURE_DEFINITIONS, load_plan
from quant_core.experiment_evaluation import evaluate_prediction_day
from quant_core.lake import sha256
from quant_core.published_experiments import PublicationReader, PublishedStudy
from quant_core.research_workflow import WorkflowStore, import_payload, validate_proposal
from legacy_ui.workspace import Workspace


def proposal():
    return dict(schema_version=1,question='历史波动率如何关联报价收益？',hypothesis='存在排序信息',mechanism='风险差异',
        horizon=20,origin='codex',sources=[dict(title='合成测试资料',url='https://example.org/paper',content_ref=None,
        published_at=None,supported_claim='原文观点',extra_inference='额外假设')],data_requirements=['冻结Mart'],
        factor_ids=list(FACTOR_IDS),evaluations=['single_factor','model_increment','portfolio'],
        evidence=[dict(source_id='quarterly_v1',type='model_increment')],next_step='检查样本与缺失')


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve()
        self.store=WorkflowStore(self.root,self.root/'data')

    def test_proposal_roundtrip_versions_actual_import_time_and_unknown_publication(self):
        key=self.store.save(proposal()); one=self.store.task(key)
        self.assertEqual(one['classification'],'historical_backfill')
        self.assertIsNone(one['proposal']['sources'][0]['published_at'])
        self.assertFalse(one['llm_service_called'])
        self.store.save(proposal(),key,1)
        self.assertEqual(self.store.task(key)['version'],2)
        self.assertEqual(self.store.task(key,1)['created_at'],one['created_at'])
        with self.assertRaises(ValueError): self.store.save(proposal(),key,1)
        exported=self.store.export(key); exported['original_record']['created_at']='1999-01-01'
        new=self.store.save(import_payload(exported))
        self.assertNotEqual(new,key)
        self.assertNotEqual(self.store.task(new)['created_at'],'1999-01-01')
        self.assertEqual(self.store.task(new)['proposal'],proposal())
        exported['original_record']['evidence'][0]['reference']['sha256']='0'*64
        with self.assertRaises(ValueError):import_payload(exported)

    def test_validation_rejects_executable_fields_types_and_fake_service(self):
        for key,value in [('python','print(1)'),('sql','select 1'),('shell','whoami'),('horizon',True),
                          ('origin','llm_api_called'),('factor_ids',[{}]),('schema_version',2)]:
            record=proposal(); record[key]=value
            with self.subTest(key=key),self.assertRaises(ValueError): validate_proposal(record)
        for value in ['javascript:alert(1)','https://u:p@example.org']:
            record=proposal(); record['sources'][0]['url']=value
            with self.assertRaises(ValueError): validate_proposal(record)
        record=proposal(); record['evidence'][0]['type']='single_factor'
        with self.assertRaises(ValueError): validate_proposal(record)

    def test_old_notes_views_drafts_are_not_rewritten(self):
        workspace=Workspace(self.root,self.root/'data')
        workspace.save('note','旧备注',dict(body='历史记录',target=dict(kind='stock',id='600811.SH',versions={})))
        workspace.save('view','旧视图',dict(page='研究总览',dates=['2025-01-01','2025-02-01']))
        workspace.save('draft','历史草稿',dict(top_n=4,hold_days=20,phase=0,versions={'review':'0'*64},hypothesis='合成夹具'))
        before={kind:workspace.list(kind) for kind in ('note','view','draft')}
        self.store.save(proposal())
        self.store.propose_factor(dict(factor_id='new_factor',name='待审核',formula='任意文字不会执行',data_requirements='尚缺数据'))
        self.assertEqual(before,{kind:workspace.list(kind) for kind in before})
        self.assertEqual(self.store.factors()[0]['execution_status'],'blocked')

    def test_workspace_refuses_data_root_and_escape(self):
        with self.assertRaises(ValueError): WorkflowStore(self.root,self.root)
        with self.assertRaises(ValueError): WorkflowStore(self.root,self.root/'data','../escape')

    def test_unknown_factor_is_saved_as_blocked_and_duplicate_not_run(self):
        record=proposal();record['factor_ids']=['new_factor']
        key=self.store.save(record)
        request=make_request('quarterly_v1',['new_factor'],'2025-01-01','2025-01-31')
        with patch('quant_core.factor_diagnostics.PublishedStudy',side_effect=AssertionError('no source access')):
            first=run_diagnostic(None,self.store,key,request)
            second=run_diagnostic(None,self.store,key,request)
        self.assertEqual(first['state'],'blocked'); self.assertIn('公式未审核',first['reason'])
        self.assertEqual(first['job_id'],second['job_id']); self.assertEqual(len(self.store.jobs()),1)
        self.assertIsNone(first['result'])

    def test_failure_has_no_success_marker_and_terminal_state_is_immutable(self):
        key=self.store.save(proposal());request=make_request('quarterly_v1',FACTOR_IDS,'2025-01-01','2025-01-31')
        with patch('quant_core.factor_diagnostics.compute_diagnostic',side_effect=RuntimeError('private text')):
            result=run_diagnostic(None,self.store,key,request)
        self.assertEqual(result['state'],'failed');self.assertNotIn('private text',result['reason'])
        self.assertFalse((self.store.root/'diagnostics'/result['job_id']/'report.json').exists())
        with self.assertRaises(ValueError): self.store.update_job(result['job_id'],'complete','overwritten')
        with self.assertRaises(ValueError): read_diagnostic(self.store,result,settings=None)

    def test_queue_prevents_parallel_and_repeated_execution(self):
        key=self.store.save(proposal());a=make_request('quarterly_v1',FACTOR_IDS,'2025-01-01','2025-01-31')
        first,created=self.store.queue(key,a);self.assertTrue(created)
        self.assertEqual(self.store.queue(key,a),(first,False))
        b=dict(a,end='2025-02-28')
        with self.assertRaises(ValueError): self.store.queue(key,b)
        self.store.update_job(first,'blocked','input missing',reason='missing')
        self.assertTrue(self.store.queue(key,b)[1])

    def test_interrupted_owner_is_recovered_only_by_explicit_runner(self):
        key=self.store.save(proposal());a=make_request('quarterly_v1',FACTOR_IDS,'2025-01-01','2025-01-31')
        job,_=self.store.queue(key,a)
        self.assertEqual(self.store.jobs()[0]['state'],'queued')
        with self.store.runner():
            self.assertEqual(self.store.jobs()[0]['state'],'failed')
            with self.assertRaises(ValueError):
                with self.store.runner(): pass
        with self.assertRaises(ValueError): self.store.diagnostic_dir('../outside')
        self.assertEqual(self.store.diagnostic_dir(job).parent,self.store.root/'diagnostics')

    def test_tampered_statistic_or_request_never_displays_as_completed(self):
        key=self.store.save(proposal());a=make_request('quarterly_v1',FACTOR_IDS,'2025-01-01','2025-01-31')
        job,_=self.store.queue(key,a);directory=self.store.diagnostic_dir(job);directory.mkdir(parents=True)
        out=directory/'daily.parquet';out.write_bytes(b'test-only')
        report=directory/'report.json';report.write_text(json.dumps(dict(status='complete',kind='single_factor_diagnostic_v1',request=a,
             outputs={'daily':dict(path=out.name,sha256=sha256(out))},inputs=[])))
        self.store.update_job(job,'running','test');self.store.update_job(job,'complete','test',result=dict(path=report.name,sha256=sha256(report)))
        row=self.store.jobs()[0];out.write_bytes(b'different')
        with self.assertRaises(ValueError):read_diagnostic(self.store,row,settings=None)
        with self.assertRaises(ValueError):run_diagnostic(None,self.store,key,a)
        self.assertEqual(len(self.store.jobs(key)),1)
        row['request']['end']='2025-01-02'
        with self.assertRaises(ValueError):read_diagnostic(self.store,row,settings=None)

    def test_source_and_method_version_cannot_be_reused(self):
        request=make_request('quarterly_v1',FACTOR_IDS,'2025-01-01','2025-01-31')
        validate_request(request)
        for field,value in [('implementation',{}),('source',dict(path='fake.json',sha256='0'*64)),('groups',True),('stage','train')]:
            bad=dict(request,**{field:value})
            with self.subTest(field=field),self.assertRaises(ValueError):validate_request(bad)


class FactorStatisticsTests(unittest.TestCase):
    def frame(self):
        return pd.DataFrame(dict(mom_5=[2.,2.,2.,2.,2.,1.,0.,np.nan],observed=[True]*7+[False],
            trade_date=pd.Timestamp('2025-01-02'),label_open_post_20=[.8,.1,.4,-.2,.3,0.,.5,np.nan]))

    def test_definitions_are_reviewed_not_guessed_and_source_digest_is_exact(self):
        for factor in FACTOR_IDS:
            row=factor_record(factor)
            self.assertEqual(len(row['implementation']['sha256']),64)
            if factor.startswith('mom_'):
                n=int(factor.split('_')[1]);self.assertEqual(row['definition']['prices'],n+1)
                self.assertEqual(row['definition']['formula'],f'close_post[T]/close_post[T-{n}]-1')
            else:self.assertEqual(row['definition'],FEATURE_DEFINITIONS[factor])
        with self.assertRaises(ValueError):factor_record('unreviewed')

    def test_average_rank_matches_existing_standard_evaluator(self):
        frame=self.frame().iloc[:7].copy()
        result,_=evaluate_factor_day(frame,'mom_5',min_samples=3)
        expected=frame.mom_5.rank(method='average').corr(frame.label_open_post_20.rank(method='average'))
        self.assertAlmostEqual(result['rank_ic'],expected)
        frame=frame.assign(score=frame.mom_5,stock_code=[f'{n:06d}.SH' for n in range(7)],security_id=[str(n) for n in range(7)],
            stage='diagnostic',mom_20=0.,label_open_post_status_20='valid',sample_reason='supervised',
            label_open_post_entry_date=pd.Timestamp('2025-01-03'),earliest_decision_at=pd.Timestamp('2025-01-03',tz='Asia/Shanghai'))
        plan=load_plan(Path(__file__).resolve().parents[1]/'config/price_volume_experiment_v1.json')
        old=evaluate_prediction_day(frame,'M0',plan.backtest)[0]
        self.assertAlmostEqual(old['rank_ic'],result['rank_ic'])

    def test_labels_do_not_change_bins_missing_is_not_zero(self):
        frame=self.frame();a,b=evaluate_factor_day(frame,'mom_5',min_samples=3)
        frame['observed']=False;frame['label_open_post_20']=np.nan
        c,d=evaluate_factor_day(frame,'mom_5',min_samples=3)
        self.assertEqual([r['selected'] for r in b],[r['selected'] for r in d])
        self.assertEqual(a['candidates'],8);self.assertEqual(a['factor_missing'],1)
        self.assertTrue(np.isnan(c['rank_ic']));self.assertTrue(all(np.isnan(r['quote_return']) for r in d))
        self.assertIn('heavy_ties',a['status']);self.assertIn('empty_strata',a['status'])

    def test_constant_small_and_constant_label_samples_report_reasons(self):
        for field,value,reason in [('mom_5',1.,'constant_or_empty_factor'),('label_open_post_20',1.,'constant_factor_or_label_in_pairs')]:
            frame=self.frame().assign(**{field:value})
            a,b=evaluate_factor_day(frame,'mom_5',min_samples=3)
            self.assertIn(reason,a['status']);self.assertTrue(np.isnan(a['rank_ic']))
        a,_=evaluate_factor_day(self.frame().iloc[:2],'mom_5',min_samples=3)
        self.assertIn('insufficient_factor_samples',a['status'])

    def test_year_summary_preserves_invalid_day_denominator(self):
        a,_=evaluate_factor_day(self.frame(),'mom_5',min_samples=3)
        b=dict(a,rank_ic=np.nan,status='insufficient_observed_pairs')
        summary=summarize(pd.DataFrame([a,b]))
        self.assertEqual(summary.days.iloc[0],2);self.assertEqual(summary.valid_days.iloc[0],1)


class PublicationSafetyTests(unittest.TestCase):
    def test_changed_hash_missing_source_and_conflicting_reference_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);path=root/'sample.json';path.write_text('{}')
            settings=SimpleNamespace(warehouse=root,data_root=root)
            reader=PublicationReader(settings);ref=dict(path=path.name,sha256=sha256(path))
            reader.file(ref)
            path.write_text('{"changed":true}')
            with self.assertRaises(ValueError): reader.file(ref)
            with self.assertRaises(ValueError): reader.file(dict(ref,sha256=sha256(path)))
            path.unlink()
            with self.assertRaises(FileNotFoundError): PublicationReader(settings).file(ref)

    def test_unfinished_unknown_schema_and_run_in_place_of_comparison_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);settings=SimpleNamespace(warehouse=root,data_root=root)
            plan=load_plan(Path(__file__).resolve().parents[1]/'config/price_volume_experiment_v1.json')
            for status,schema in [('failed',1),('complete',9),('complete',1)]:
                path=root/f'{status}{schema}.json'
                path.write_text(json.dumps(dict(kind='price_volume_experiment_v1',schema_version=schema,status=status,
                    research_ready=False,configuration=plan.record(),plan_hash=plan.plan_hash,protection={'inputs':[]},outputs={})))
                with self.assertRaises(ValueError):PublishedStudy(settings,dict(path=path.name,sha256=sha256(path)))


if __name__=='__main__': unittest.main()
