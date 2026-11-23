"""Safe cancellation, task logs, implementation snapshots and model persistence."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
import unittest

import numpy as np

from quant_core.lab_implementation import capture_source, confirm_source
from quant_core.lab_spec import defaults
from quant_core.lab_store import LabStore
from quant_core.lab_tasks import JobCancelled, append_log, log_failure, read_log, report_progress, request_cancel
from quant_core.lab_training import fit


class TaskTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.patch_root = patch('quant_core.lab_store.PROJECT_ROOT', self.root)
        self.patch_root.start()
        self.addCleanup(self.patch_root.stop)
        self.patch_pins = patch('quant_core.lab_store.source_pins', return_value={})
        self.patch_pins.start()
        self.addCleanup(self.patch_pins.stop)
        self.store = LabStore(SimpleNamespace(warehouse=self.root/'data/warehouse', data_root=self.root/'data'))
        self.key, _ = self.store.register(defaults(), uuid4().hex)

    def test_running_cancel_cannot_be_overwritten_by_progress_or_publication(self):
        self.store.set_state(self.key, 'running', '准备')
        report_progress(self.store, self.key, '读取输入')
        self.assertTrue(request_cancel(self.store, self.key))
        self.assertEqual(self.store.get(self.key)['state'], 'cancelling')
        with self.assertRaises(JobCancelled):
            report_progress(self.store, self.key, '已经训练')
        (self.store.output/self.key).mkdir(parents=True)
        with self.assertRaises(JobCancelled):
            self.store.publish(self.key, dict(id=self.key))
        self.assertIsNone(self.store.get(self.key)['published'])
        with self.assertRaises(ValueError):
            self.store.result(self.key)

    def test_queued_cancel_and_completed_task_are_idempotent(self):
        self.assertTrue(request_cancel(self.store, self.key))
        self.assertFalse(request_cancel(self.store, self.key))
        self.assertEqual(self.store.get(self.key)['state'], 'cancelled')
        with patch('quant_core.lab_store.subprocess.Popen') as launch:
            self.store.launch(self.key)
        launch.assert_not_called()
        self.store.set_state(self.key, 'complete', '已发布')
        self.assertFalse(request_cancel(self.store, self.key))

    def test_logs_are_bounded_read_only_and_omit_exception_arguments(self):
        before = self.store.get(self.key)
        self.assertEqual(read_log(self.store, self.key), '')
        self.assertEqual(self.store.get(self.key), before)
        append_log(self.store, self.key, 'progress ' + 'x'*200)
        try:
            raise ValueError('password=synthetic-secret; private research amount=123')
        except ValueError as error:
            log_failure(self.store, self.key, error)
        text = read_log(self.store, self.key)
        self.assertIn('FAILED ValueError', text)
        self.assertIn('test_lab_tasks.py:', text)
        self.assertNotIn('synthetic-secret', text)
        self.assertNotIn('private research', text)
        self.assertLessEqual(len(read_log(self.store, self.key, 24).encode()), 24)
        with self.assertRaises(ValueError):
            read_log(self.store, '../invalid')

    def test_launch_captures_stderr_and_uses_unbuffered_hidden_worker(self):
        python = self.root/'python.exe'
        python.touch()
        with patch.dict('os.environ', {'QUANT_LAB_PYTHON':str(python)}), \
                patch('quant_core.lab_store.subprocess.Popen', return_value=SimpleNamespace(pid=123)) as launch:
            self.store.launch(self.key)
        args, kwargs = launch.call_args
        self.assertIn('-u', args[0])
        self.assertIn('worker.log', str(kwargs['stdout'].name))
        self.assertEqual(self.store.get(self.key)['pid'], 123)

    def test_source_snapshot_keeps_indirect_dependencies_and_dirty_changes(self):
        for name in ('src/quant_core/lake.py','src/quant_core/nested/extra.py','scripts/research_lab.py',
                     'scripts/_bootstrap.py','config/market_formula_inputs_v1.json'):
            path = self.root/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('# synthetic\n', encoding='utf8')
        output = self.root/'run'
        with patch('quant_core.lab_implementation.subprocess.run', return_value=SimpleNamespace(stdout=b'fixture')):
            record = capture_source(output, root=self.root)
        self.assertTrue(record['dirty'])
        self.assertTrue((output/'implementation/src/quant_core/nested/extra.py').is_file())
        self.assertTrue((output/'implementation/config/market_formula_inputs_v1.json').is_file())
        confirm_source(record, root=self.root)
        (self.root/'src/quant_core/lake.py').write_text('# changed\n', encoding='utf8')
        with self.assertRaises(ValueError):
            confirm_source(record, root=self.root)

    def test_three_algorithms_preserve_predictions_with_missing_indicators(self):
        generator = np.random.default_rng(7)
        values = generator.normal(size=(300, 2)).astype('float32')
        values[::7, 0] = np.nan
        matrix = np.column_stack([values, np.isnan(values).astype('float32')])
        target = np.nan_to_num(values[:,0])*.1 + values[:,1]*.2
        for algorithm in ('Ridge','XGBoost','LightGBM'):
            with self.subTest(algorithm=algorithm):
                folder = self.root/algorithm
                folder.mkdir()
                spec = defaults() | dict(algorithm=algorithm, factors=['mom_5','mom_10'], rounds=3,
                                         model_features=['mom_5','mom_10','mom_5__missing','mom_10__missing'])
                predict, path = fit(spec, matrix, target, folder)
                self.assertTrue(path.is_file())
                self.assertTrue(np.isfinite(predict(matrix)).all())


if __name__ == '__main__':
    unittest.main()
