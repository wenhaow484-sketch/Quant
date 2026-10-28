"""Independent audit regressions: synthetic inputs and isolated local storage only."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core.bulk_quality import validate_response
from quant_core.bulk_runner import run_pilot_tasks
from quant_core.bulk_tasks import TaskStore, bulk_settings, task_spec
from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.lake import Lake, json_new
from quant_core.provider import ProviderError
from quant_core.research_cache import calendar_from_cache


def trade_task():
    return task_spec('get_trade_list', {'date': ['20230601'], 'exchange': 'SH'},
                     expected_dates=['20230601'])


class InterruptedProvider:
    meta = {'source': 'synthetic'}
    sensitive_values = ()

    def __init__(self):
        self.calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def fetch(self, *_):
        self.calls += 1
        raise KeyboardInterrupt('synthetic interruption before Raw registration')


class BulkReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='bulk-review-', dir=PROJECT_ROOT / '.tmp')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {'QUANT_DATA_ROOT': str(self.root / 'data')})
        env.start()
        self.addCleanup(env.stop)
        config = self.root / 'config.toml'
        config.write_text('[paths]\ndata_root=' + json.dumps((self.root / 'data').as_posix()), encoding='utf-8')
        self.settings = load_settings(config)

    def test_repeated_interruption_cannot_trigger_a_third_business_attempt(self):
        task, provider = trade_task(), InterruptedProvider()
        for _ in range(2):
            with self.assertRaises(KeyboardInterrupt):
                run_pilot_tasks(self.settings, [task], provider_factory=lambda: provider)
        result = run_pilot_tasks(self.settings, [task],
            provider_factory=lambda: self.fail('attempt limit must be checked before authentication'))
        self.assertEqual(result['states'], {'FAILED': 1})
        self.assertEqual(result['new_business_calls'], 0)
        self.assertEqual(result['used_business_calls'], 2)
        self.assertEqual(provider.calls, 2)

    def test_reservation_enforces_task_attempt_limit_without_spending_budget(self):
        task = trade_task()
        with Lake(bulk_settings(self.settings)) as lake:
            store = TaskStore(lake)
            store.register([task])
            store.reserve(task['task_id'])
            store.recover()
            store.reserve(task['task_id'])
            store.recover()
            with self.assertRaises(ProviderError):
                store.reserve(task['task_id'])
            self.assertEqual(store.used(), 2)

    def test_registered_raw_on_second_attempt_is_still_recovered(self):
        task = trade_task()
        with Lake(bulk_settings(self.settings)) as lake:
            store = TaskStore(lake)
            store.register([task])
            store.reserve(task['task_id'])
            store.recover()
            store.reserve(task['task_id'])
            record = lake.save_raw(task['method'], task['params'],
                pd.DataFrame({'symbol': ['000001.SZ'], 'date': ['20230601']}),
                {'source': 'synthetic', 'bulk_task_id': task['task_id']})
            store.mark(task['task_id'], 'RUNNING', batch=record['batch_id'])
        result = run_pilot_tasks(self.settings, [task],
            provider_factory=lambda: self.fail('registered Raw must be reused'))
        self.assertEqual(result['states'], {'COMPLETED': 1})
        self.assertEqual(result['used_business_calls'], 2)
        self.assertEqual(result['new_business_calls'], 0)

    def test_corrupt_registered_raw_before_task_link_is_terminal_without_redownload(self):
        task = trade_task()
        with Lake(bulk_settings(self.settings)) as lake:
            store = TaskStore(lake)
            store.register([task])
            store.reserve(task['task_id'])
            record = lake.save_raw(task['method'], task['params'],
                pd.DataFrame({'symbol': ['000001.SZ'], 'date': ['20230601']}),
                {'source': 'synthetic', 'bulk_task_id': task['task_id']})
            # 模拟Raw已登记但任务尚未关联的崩溃窗口，随后发现缓存损坏。
            meta = lake.load_meta(record)
            lake.path(meta['parquet_path']).write_bytes(b'synthetic corruption')
        result = run_pilot_tasks(self.settings, [task],
            provider_factory=lambda: self.fail('corrupt cached Raw cannot trigger authentication'))
        self.assertEqual(result['states'], {'FAILED': 1})
        self.assertEqual(result['used_business_calls'], 1)
        with Lake(bulk_settings(self.settings)) as lake:
            self.assertEqual(TaskStore(lake).tasks()[0]['category'], 'cached_integrity')

    @staticmethod
    def calendar_record():
        frame = pd.DataFrame({'nature_date': ['20230601', '20230602', '20230603'],
                              'is_trade': [1, 1, 0], 'exchange': ['SH'] * 3})
        meta = {'params': {'start_date': '20230601', 'end_date': '20230603', 'exchange': 'SH'},
                'evidence_id': 'synthetic_calendar', 'fetched_at': '2024-01-01T00:00:00Z'}
        return frame, meta

    def test_calendar_missing_natural_date_is_rejected(self):
        frame, meta = self.calendar_record()
        with self.assertRaises(ValueError):
            calendar_from_cache([(frame.drop(index=1), meta)])

    def test_calendar_other_market_cannot_overwrite_shsz_sessions(self):
        frame, meta = self.calendar_record()
        foreign = frame.assign(exchange='HK', is_trade=[0, 1, 0])
        other = meta | {'params': meta['params'] | {'exchange': 'HK'},
                        'evidence_id': 'foreign', 'fetched_at': '2024-02-01T00:00:00Z'}
        with self.assertRaises(ValueError):
            calendar_from_cache([(frame, meta), (foreign, other)])

    def test_calendar_response_exchange_must_match_request(self):
        frame, meta = self.calendar_record()
        with self.assertRaises(ValueError):
            calendar_from_cache([(frame.assign(exchange='HK'), meta)])

    def test_calendar_response_cannot_exceed_requested_range(self):
        frame, meta = self.calendar_record()
        with self.assertRaises(ValueError):
            calendar_from_cache([(frame, meta | {'params': meta['params'] | {'end_date': '20230602'}})])

    def test_complete_calendar_keeps_closed_days_out_of_sessions(self):
        frame, meta = self.calendar_record()
        self.assertEqual(list(calendar_from_cache([(frame, meta)], required_range=('20230601', '20230603'))),
                         list(pd.to_datetime(['2023-06-01', '2023-06-02'])))

    def test_short_complete_calendar_does_not_prove_full_feature_and_label_window(self):
        frame, meta = self.calendar_record()
        with self.assertRaises(ValueError):
            calendar_from_cache([(frame, meta)], required_range=('20230501', '20230731'))

    def test_trading_day_only_response_does_not_prove_natural_day_coverage(self):
        frame, meta = self.calendar_record()
        filtered = meta | {'params': meta['params'] | {'is_trading_day': 1}}
        self.assertEqual(len(calendar_from_cache([(frame.iloc[:2], filtered)])), 2)
        with self.assertRaises(ValueError):
            calendar_from_cache([(frame.iloc[:2], filtered)], required_range=('20230601', '20230603'))

    def test_mixed_date_formats_cannot_hide_conflicting_quote_keys(self):
        frame = pd.DataFrame({'symbol': ['000001.SZ'] * 2,
                              'date': ['20230601', '2023-06-01'], 'close': [10., 11.]})
        result = validate_response('get_stock_daily_post',
            {'symbol': ['000001.SZ'], 'start_date': '20230601', 'end_date': '20230601'},
            {'keys': [['000001.SZ', '20230601']]}, frame)
        self.assertFalse(result['pass'])
        self.assertTrue(any(f['check'] == 'conflicting_business_keys' for f in result['findings']))

    def test_boolean_response_must_honor_explicit_filter(self):
        for method, field in [('get_suspended_list', 'is_suspended'), ('get_st_list', 'is_st')]:
            with self.subTest(method=method):
                result = validate_response(method,
                    {'start_date': '20230601', 'end_date': '20230601', field: True}, {},
                    pd.DataFrame({'symbol': ['000001.SZ'], 'date': ['20230601'], field: [False]}))
                self.assertFalse(result['pass'])

    @staticmethod
    def quote_row():
        return dict(symbol='000001.SZ', date='20230601', open=10., high=11., low=9.,
                    close=10.5, volume=100., amount=1050., pre_close=10., trade_status=0,
                    limit_up=11., limit_down=9.)

    def test_quote_missing_downstream_required_limit_fields_is_rejected(self):
        frame = pd.DataFrame([self.quote_row()]).drop(columns=['limit_up', 'limit_down'])
        result = validate_response('get_stock_daily',
            {'symbol': ['000001.SZ'], 'start_date': '20230601', 'end_date': '20230601', 'fields': []},
            {'keys': [['000001.SZ', '20230601']]}, frame)
        self.assertFalse(result['pass'])

    def test_unknown_trade_status_cannot_mark_task_complete(self):
        result = validate_response('get_stock_daily',
            {'symbol': ['000001.SZ'], 'start_date': '20230601', 'end_date': '20230601'}, {},
            pd.DataFrame([self.quote_row() | {'trade_status': 2}]))
        self.assertFalse(result['pass'])

    def test_interrupted_json_write_is_retryable_and_never_visible_as_final(self):
        target = self.root / 'manifest.json'

        def interrupt(value, handle, **_):
            handle.write('{"partial":')
            raise KeyboardInterrupt('synthetic crash during manifest write')

        with patch('quant_core.lake.json.dump', side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                json_new(target, {'complete': True})
        self.assertFalse(target.exists())
        json_new(target, {'complete': True})
        self.assertEqual(json.loads(target.read_text(encoding='utf-8')), {'complete': True})

    def test_existing_json_is_never_overwritten(self):
        target = self.root / 'manifest.json'
        json_new(target, {'original': True})
        original = target.read_bytes()
        with self.assertRaises(FileExistsError):
            json_new(target, {'original': False})
        self.assertEqual(target.read_bytes(), original)
