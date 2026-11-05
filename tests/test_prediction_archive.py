import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import duckdb
import numpy as np
import pandas as pd

from quant_core.lake import parquet_new, sha256
from quant_core.market_month import file_reference
from quant_core.prediction_archive import (aware, classify_record, _append, verify_archive,
    archive_root, exclusive_archive, capture_prediction, append_evaluation)


class PredictionArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root=Path(self.temp.name)
        self.settings=SimpleNamespace(warehouse=root,data_root=root,reports=root/'reports')
        self.now=pd.Timestamp('2026-11-05T15:20:00+08:00')
        self.snapshot=dict(planned_decision_at='2026-11-06T09:30:00+08:00',data_cutoff_at='2026-11-05T15:00:00+08:00',
            created_at='2026-11-05T15:15:00+08:00',data_retrieved_at='2026-11-05T15:05:00+08:00',
            mode='incremental',validation_status='verified_incremental_snapshot',quality_gaps=[],available_at='2026-11-05T15:10:00+08:00')
        self.model=dict(actual_fit_completed_at='2026-11-05T15:12:00+08:00',fit_cutoff='2026-09-30T15:01:00+08:00')
        self.rows=pd.DataFrame(dict(stock_code=[f'{i:06d}.SH' for i in range(6)],security_id=[f'id{i}' for i in range(6)],
            trade_date=pd.Timestamp('2026-09-01'),score=[.3,.2,.2,.1,0.,-.1],rank=list(range(1,7))))
        self.target=dict(name='label_open_post_20',maturity='label_open_post_available_at_20',valid='label_open_post_valid_20')

    def prediction(self):
        with patch('quant_core.prediction_archive.actual_now',return_value=self.now):
            return _append(self.settings,'prediction_record_v1',dict(target=self.target,record_mode='historical_replay'),
                self.rows,[],generated_at=self.now)

    def test_prospective_clock_and_evidence_gates(self):
        self.assertEqual(classify_record('prospective',self.now,self.snapshot,self.model),'prospective')
        late=self.now+pd.Timedelta(days=1)
        with self.assertRaises(ValueError):classify_record('prospective',late,self.snapshot,self.model)
        self.assertEqual(classify_record('late_generated',late,self.snapshot,self.model),'late_generated')
        self.assertEqual(classify_record('historical_replay',late,self.snapshot,self.model),'historical_replay')
        with self.assertRaises(ValueError):classify_record('late_generated',self.now,self.snapshot,self.model)
        for key,value in [('mode','historical_replay'),('data_retrieved_at',None),('quality_gaps',['unknown']),
                ('validation_status','assumed'),('available_at','2026-11-06T15:00:00+08:00'),
                ('data_cutoff_at','2026-11-06T15:00:00+08:00'),('created_at','2026-11-06T15:00:00+08:00'),
                ('data_retrieved_at','2026-11-06T15:00:00+08:00')]:
            snapshot=dict(self.snapshot,**{key:value})
            with self.subTest(key=key,value=value),self.assertRaises(ValueError):
                classify_record('prospective',self.now,snapshot,self.model)
        with self.assertRaises(ValueError):aware('2026-11-05T15:00:00')
        with self.assertRaises(ValueError):classify_record('prospective',self.now,self.snapshot,dict(self.model,actual_fit_completed_at=str(late)))
        with self.assertRaises(ValueError):classify_record('prospective',self.now,self.snapshot,dict(self.model,fit_cutoff=str(late)))

    def test_request_cannot_supply_historical_generation_time(self):
        request=dict(schema_version=1,snapshot=dict(path='x.json',sha256='0'*64),mode='prospective',generated_at='2020-01-01')
        with self.assertRaisesRegex(ValueError,'字段'):capture_prediction(self.settings,request)

    def test_hash_chain_adds_new_files_and_detects_changed_rows(self):
        a=self.prediction()
        paths=[p for p in archive_root(self.settings).rglob('*') if p.is_file()]
        before={p:sha256(p) for p in paths}
        b=self.prediction()
        self.assertNotEqual(a,b)
        self.assertEqual(before,{p:sha256(p) for p in paths})
        entries=verify_archive(self.settings)
        self.assertEqual(len(entries),2)
        self.assertEqual(entries[1]['event']['previous'],a)
        row_path=self.settings.warehouse/entries[0]['record']['outputs']['rows']['path']
        with row_path.open('ab') as f:f.write(b'changed')
        with self.assertRaisesRegex(ValueError,'哈希'):verify_archive(self.settings)

    def test_chain_detects_missing_event_and_bad_parent(self):
        self.prediction();self.prediction()
        path=archive_root(self.settings)/'events/00000001.json'
        original=path.read_bytes();path.unlink()
        with self.assertRaisesRegex(ValueError,'不连续'):verify_archive(self.settings)
        path.write_bytes(original)
        second=archive_root(self.settings)/'events/00000002.json'
        event=json.loads(second.read_text());event['previous']=None
        second.write_text(json.dumps(event),encoding='utf-8')
        with self.assertRaisesRegex(ValueError,'哈希链'):verify_archive(self.settings)

    def test_failed_write_or_changed_source_never_commits_event(self):
        with patch('quant_core.prediction_archive.parquet_new',side_effect=RuntimeError('disk full')):
            with self.assertRaises(RuntimeError):self.prediction()
        self.assertEqual(verify_archive(self.settings),[])
        self.assertFalse((archive_root(self.settings)/'.writer.lock').exists())
        source=self.settings.warehouse/'source.txt';source.write_text('first')
        ref=file_reference(self.settings,source);source.write_text('changed')
        with self.assertRaises(ValueError):
            _append(self.settings,'prediction_record_v1',dict(target=self.target),self.rows,[ref],generated_at=self.now)
        self.assertEqual(verify_archive(self.settings),[])

    def test_unknown_writer_lock_is_preserved(self):
        root=archive_root(self.settings);root.mkdir(parents=True)
        lock=root/'.writer.lock';lock.write_text('unknown')
        with self.assertRaises(ValueError):
            with exclusive_archive(root):pass
        self.assertEqual(lock.read_text(),'unknown')

    def test_mature_evaluations_append_without_rewriting_prediction(self):
        event=self.prediction()
        first=verify_archive(self.settings)[0]
        original=self.settings.warehouse/first['record']['outputs']['rows']['path']
        digest=sha256(original)
        labels=self.rows[['stock_code','security_id','trade_date']].copy()
        labels[self.target['name']]=[.1,.2,.3,999.,.5,.6]
        labels[self.target['valid']]=[True,True,True,True,False,True]
        labels[self.target['maturity']]=self.now-pd.Timedelta(days=1)
        labels.loc[3,self.target['maturity']]=self.now+pd.Timedelta(days=1)
        source=self.settings.warehouse/'labels.parquet';parquet_new(labels,source)
        ref=file_reference(self.settings,source)
        with patch('quant_core.prediction_archive.actual_now',return_value=self.now):
            evaluation=append_evaluation(self.settings,event,ref)
        entries=verify_archive(self.settings)
        record=entries[-1]['record'];self.assertEqual(record['metrics']['observed'],4)
        self.assertEqual(record['prediction_event'],event)
        with duckdb.connect() as con:
            rows=con.execute('SELECT * FROM read_parquet(?)',[str(self.settings.warehouse/record['outputs']['rows']['path'])]).df()
        self.assertTrue(rows.loc[rows.security_id.eq('id3'),self.target['name']].isna().all())
        known=rows.loc[rows.observed_at_evaluation]
        expected=known.score.rank(method='average').corr(known[self.target['name']].rank(method='average'))
        self.assertAlmostEqual(record['metrics']['rank_ic'],expected)
        with patch('quant_core.prediction_archive.actual_now',return_value=self.now+pd.Timedelta(days=2)):
            append_evaluation(self.settings,event,ref)
        self.assertEqual(len(verify_archive(self.settings)),3)
        self.assertEqual(verify_archive(self.settings)[-1]['record']['metrics']['observed'],5)
        self.assertEqual(sha256(original),digest)
        with self.assertRaises(ValueError):append_evaluation(self.settings,evaluation,ref)

    def test_pending_labels_are_unknown_not_zero_returns(self):
        event=self.prediction();labels=self.rows[['stock_code','security_id','trade_date']].copy()
        labels[self.target['name']]=123.;labels[self.target['valid']]=True
        labels[self.target['maturity']]=self.now+pd.Timedelta(days=30)
        source=self.settings.warehouse/'future.parquet';parquet_new(labels,source)
        with patch('quant_core.prediction_archive.actual_now',return_value=self.now):
            append_evaluation(self.settings,event,file_reference(self.settings,source))
        record=verify_archive(self.settings)[-1]['record']
        self.assertEqual(record['evaluation_status'],'pending_no_mature_labels')
        self.assertEqual(record['metrics']['observed'],0)
        self.assertIsNone(record['metrics']['ic'])
        self.assertIsNone(record['metrics']['top4_observed_quote_mean'])


if __name__=='__main__':unittest.main()
