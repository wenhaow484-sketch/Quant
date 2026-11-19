import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.research_sample import collect_research_sample
from quant_core.research_storage import query_research_snapshot, write_monthly_snapshot, write_research_snapshot


class ResearchStorageTests(unittest.TestCase):
    def setUp(self):
        root = PROJECT_ROOT / '.tmp'
        root.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(prefix='research-store-', dir=root)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        environment = patch.dict(os.environ, {'QUANT_DATA_ROOT': str(self.root / 'data')})
        environment.start()
        self.addCleanup(environment.stop)
        config = self.root / 'local.toml'
        config.write_text('[paths]\ndata_root = ' + json.dumps((self.root / 'data').as_posix()), encoding='utf-8')
        self.settings = load_settings(config)
        frame = pd.DataFrame({'stock_code': ['000001.SZ', '000001.SZ'],
                              'trade_date': pd.to_datetime(['2023-01-03', '2023-02-01']),
                              'close_post': [10., 11.], 'research_ready': [False, False]})
        self.tables = {'dataset': frame}

    def test_rerun_reuses_identical_files_and_query_is_explicit(self):
        first = write_research_snapshot(self.settings, self.tables, [{'evidence': 'synthetic'}])
        second = write_research_snapshot(self.settings, self.tables, [{'evidence': 'synthetic'}])
        self.assertEqual(first['fingerprint'], second['fingerprint'])
        self.assertEqual((first['created_partitions'], second['created_partitions'], second['reused_partitions']), (2, 0, 2))
        frame = query_research_snapshot(self.settings, Path(first['manifest']), 'SELECT count(*) AS n FROM sample.dataset')
        self.assertEqual(frame.iloc[0].n, 2)
        self.assertFalse(self.settings.catalog.exists())

    def test_historical_revision_only_rewrites_affected_month_and_preserves_old_snapshot(self):
        first = write_research_snapshot(self.settings, self.tables, [{'evidence': 'original'}])
        revised = self.tables['dataset'].copy(); revised.loc[1, 'close_post'] = 20.
        second = write_research_snapshot(self.settings, {'dataset': revised}, [{'evidence': 'revision'}])
        self.assertEqual((second['created_partitions'], second['reused_partitions']), (1, 1))
        old = query_research_snapshot(self.settings, Path(first['manifest']), 'SELECT sum(close_post) AS total FROM sample.dataset')
        new = query_research_snapshot(self.settings, Path(second['manifest']), 'SELECT sum(close_post) AS total FROM sample.dataset')
        self.assertEqual((old.iloc[0].total, new.iloc[0].total), (21., 30.))

    def test_tampering_path_escape_and_mutating_sql_are_rejected(self):
        result = write_research_snapshot(self.settings, self.tables, [])
        manifest = Path(result['manifest'])
        for sql in ('DELETE FROM sample.dataset', 'SELECT 1; SELECT 2'):
            with self.assertRaises(ValueError):
                query_research_snapshot(self.settings, manifest, sql)
        with self.assertRaises(ValueError):
            query_research_snapshot(self.settings, self.root / 'outside.json', 'SELECT 1')
        data = json.loads(manifest.read_text(encoding='utf-8'))
        part = self.settings.mart / 'candidate/sh_sz' / data['files'][0]['path']
        part.write_bytes(b'synthetic corruption')
        with self.assertRaises(ValueError):
            query_research_snapshot(self.settings, manifest, 'SELECT * FROM sample.dataset')

    def test_existing_writer_lock_is_preserved_and_duplicates_fail(self):
        self.settings.state.mkdir(parents=True)
        lock = self.settings.state / 'writer.lock'
        lock.write_text('another writer', encoding='utf-8')
        with self.assertRaises(FileExistsError):
            write_research_snapshot(self.settings, self.tables, [])
        self.assertEqual(lock.read_text(encoding='utf-8'), 'another writer')
        lock.unlink()
        with self.assertRaises(ValueError):
            write_research_snapshot(self.settings, {'dataset': pd.concat([self.tables['dataset']]*2)}, [])
        self.assertFalse(lock.exists())

    def test_label_snapshot_waits_for_other_writer_and_preserves_lock_on_timeout(self):
        self.settings.state.mkdir(parents=True)
        lock = self.settings.state / 'writer.lock'
        lock.write_text('other writer', encoding='utf-8')
        options = dict(root=self.settings.mart / 'labels', allowed_tables=('dataset',),
                       policy_version='synthetic', lock_timeout=1)
        with patch('quant_core.research_storage.time.monotonic', side_effect=[10, 12]):
            with self.assertRaises(FileExistsError):
                write_monthly_snapshot(self.settings, self.tables, [], **options)
        self.assertEqual(lock.read_text(encoding='utf-8'), 'other writer')
        with patch('quant_core.research_storage.time.sleep', side_effect=lambda _: lock.unlink()) as wait:
            result = write_monthly_snapshot(self.settings, self.tables, [], **options)
        wait.assert_called_once()
        self.assertEqual(result['created_partitions'], 2)
        self.assertFalse(lock.exists())

    def test_completed_raw_requests_reuse_without_entering_provider(self):
        class Fake:
            meta = {'scope': 'synthetic'}
            sensitive_values = ()
            def __init__(self, *args, **kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def fetch(self, method, params):
                return pd.DataFrame({'symbol': ['000001.SZ'], 'date': [params['start_date']]})
        with patch('quant_core.research_sample.ResearchSampleProvider', Fake):
            first = collect_research_sample(self.settings)
        with patch('quant_core.research_sample.ResearchSampleProvider', side_effect=AssertionError('no API')):
            second = collect_research_sample(self.settings)
        self.assertFalse(any(c['reused'] for c in first))
        self.assertTrue(all(c['reused'] for c in second))
        self.assertFalse(self.settings.catalog.exists())


if __name__ == '__main__':
    unittest.main()
