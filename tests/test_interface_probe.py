"""纯离线调查边界和集合语义；不据此证明真实市场数据质量。"""
import json
from pathlib import Path
import tempfile
import unittest

import duckdb
import pandas as pd

from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.interface_probe import (PandaDataProbeProvider, candidate_union, compare_daily_quotes, probe_plan,
                                        probe_settings, run_probe)
from quant_core.lake import Lake
from quant_core.pipeline import validate_plan
from quant_core.provider import PandaDataProvider, ProviderError


class _FakeProbe:
    meta = {'scope': 'synthetic'}
    sensitive_values = ()

    def __enter__(self):
        self.calls = []
        return self

    def __exit__(self, *_):
        return False

    def fetch(self, method, params):
        self.calls.append((method, params))
        return pd.DataFrame({'symbol': ['000001.SZ'], 'date': [params['start_date']], 'test_only': [True]})


class InterfaceProbeTests(unittest.TestCase):
    def setUp(self):
        scratch = PROJECT_ROOT / '.tmp'
        scratch.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(prefix='interface-probe-', dir=scratch)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        config = self.root / 'config.toml'
        config.write_text('[paths]\ndata_root = ' + json.dumps((self.root / 'data').as_posix()), encoding='utf-8')
        self.settings = load_settings(config)

    def test_fixed_plan_blocks_new_stock_date_fields_and_mass_requests(self):
        probe = PandaDataProbeProvider(self.settings)
        for item in probe_plan():
            probe._params(item['method'], item['params'])
        for params in ({'symbol': '600000.SH', 'start_date': '20230710', 'end_date': '20230712'},
                       {'start_date': '20200101', 'end_date': '20231231', 'is_suspended': True},
                       dict(probe_plan()[0]['params'], token='synthetic-secret')):
            with self.assertRaises(ProviderError):
                probe._params('get_suspended_list', params)
        self.assertEqual(len(probe_plan()), 13)
        self.assertFalse(probe.allow_http)

    def test_new_methods_do_not_expand_default_sample_or_core(self):
        item = probe_plan()[0]
        with self.assertRaises(ProviderError):
            PandaDataProvider(self.settings)._params(item['method'], item['params'])
        with self.assertRaises(ValueError):
            validate_plan([item])

    def test_probe_isolated_from_main_and_rerun_needs_no_provider(self):
        with Lake(self.settings) as main:
            before = main.con.execute('SELECT count(*) FROM raw_batches').fetchone()[0]
        original_hash = self.settings.catalog.read_bytes()
        fake = _FakeProbe()
        result = run_probe(self.settings, provider=fake)
        self.assertEqual(result['downloaded'], 13)
        self.assertEqual(len(fake.calls), 13)
        self.assertEqual(self.settings.catalog.read_bytes(), original_hash)
        self.assertEqual(before, 0)
        class ForbiddenProvider:
            def __enter__(self):
                raise AssertionError('命中缓存不得登录')
        again = run_probe(self.settings, provider=ForbiddenProvider())
        self.assertEqual((again['downloaded'], again['reused']), (0, 13))
        with duckdb.connect(str(probe_settings(self.settings).catalog), read_only=True) as con:
            self.assertEqual(con.execute('SELECT count(*) FROM raw_batches').fetchone()[0], 13)
            self.assertEqual(con.execute('SELECT count(*) FROM snapshots').fetchone()[0], 0)

    def test_union_reports_overlap_without_inferring_listing_st_or_false_halt(self):
        day = '20230504'
        trade = pd.DataFrame({'symbol': ['000001.SZ', '600000.SH'], 'date': [day, day]})
        suspended = pd.DataFrame({'symbol': ['600000.SH', '002411.SZ'],
                                  'date': [day, day], 'is_suspended': [True, True]})
        union, counts = candidate_union(trade, suspended, day, 'is_suspended')
        self.assertEqual(counts, dict(trade=2, suspended=2, overlap=1, union=3, complete=False))
        self.assertTrue(union.is_st.isna().all())
        self.assertTrue(union.listed_asof.isna().all())
        self.assertTrue(union.loc[union.stock_code.eq('000001.SZ'), 'is_suspended'].isna().all())

    def test_union_rejects_duplicates_other_dates_nulls_and_unverified_booleans(self):
        trade = pd.DataFrame({'symbol': ['000001.SZ'], 'date': ['20230504']})
        valid = trade.assign(is_suspended=True)
        invalid = [pd.concat([valid, valid]), valid.assign(date='20230505'),
                   valid.assign(is_suspended='1'), valid.assign(symbol=None)]
        for frame in invalid:
            with self.subTest(frame=frame.to_dict('list')), self.assertRaises(ValueError):
                candidate_union(trade, frame, '20230504', 'is_suspended')

    def test_scoped_catalog_rejects_escape(self):
        from unittest.mock import patch
        from quant_core import interface_probe
        with patch.object(interface_probe, 'within_root', side_effect=ValueError('越界')):
            with self.assertRaises(ValueError):
                probe_settings(self.settings)

    def test_quote_comparison_detects_hybrid_preclose_volume_and_missing_keys(self):
        plain = pd.DataFrame({'symbol': ['000001.SZ'], 'date': ['20230614'],
                              'close': [10.0], 'pre_close': [9.9], 'volume': [100.0], 'amount': [1000.0]})
        post = plain.assign(close=1000.0, volume=1.0)
        result = compare_daily_quotes(plain, post)
        self.assertFalse(result['fields']['close']['equal'])
        self.assertTrue(result['fields']['pre_close']['equal'])
        self.assertFalse(result['fields']['volume']['equal'])
        self.assertTrue(result['fields']['amount']['equal'])
        self.assertFalse(result['pit_verified'])
        self.assertEqual(compare_daily_quotes(plain.iloc[:0], post)['missing_plain_rows'], 1)
        with self.assertRaises(ValueError):
            compare_daily_quotes(pd.concat([plain, plain]), post)

    def test_quote_comparison_nonfinite_is_not_equal_or_validated(self):
        frame = pd.DataFrame({'symbol': ['000001.SZ'], 'date': ['20230614'], 'close': [float('inf')]})
        result = compare_daily_quotes(frame, frame)
        self.assertEqual(result['fields']['close']['comparable_rows'], 0)
        self.assertFalse(result['fields']['close']['equal'])


if __name__ == '__main__':
    unittest.main()
