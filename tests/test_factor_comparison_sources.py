import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quant_core.market_month import file_reference
from quant_core.published_experiments import PublicationReader
from quant_core.mining_service import published_comparison


class ComparisonPublicationTests(unittest.TestCase):
    def test_archived_pair_survives_pointer_move_and_checks_original_digest(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            settings = SimpleNamespace(warehouse=root, reports=root/'reports', state=root/'state')
            receipt = root/'research'/'factors'/'factor_mining_release_20261122.json'
            pointer = settings.state/'factor_mining_v1'/'comparison.json'
            report = settings.reports/'factor_mining_v1'/'archive'/'comparison.json'
            for path in (receipt, pointer, report):
                path.parent.mkdir(parents=True)
            admission = {'path': 'reports/factor_mining_v1/archive/release.json', 'sha256': '1'*64}
            rec = {'study': 'archive'}
            original = {'kind': 'factor_mining_comparison_v1', 'source': admission, 'accounts': []}
            report.write_text(json.dumps(original), encoding='utf-8')
            pin = file_reference(settings, report)
            pointer.write_text(json.dumps({'path': 'other/comparison.json', 'sha256':'2'*64}), encoding='utf-8')
            receipt.write_text(json.dumps({'admission': admission, 'comparison': pin}), encoding='utf-8')
            reader = PublicationReader(settings)
            with patch('quant_core.mining_service.PROJECT_ROOT', root):
                self.assertEqual(published_comparison(settings, reader, rec, admission), original)
                with self.assertRaisesRegex(ValueError, '缺少'):
                    published_comparison(settings, reader, rec, {**admission, 'sha256': '3'*64})
                report.write_text(json.dumps({**original, 'accounts': ['altered']}), encoding='utf-8')
                with self.assertRaises(ValueError):
                    published_comparison(settings, reader, rec, admission)
