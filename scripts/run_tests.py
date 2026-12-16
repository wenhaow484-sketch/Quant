"""在隔离库运行合成测试，显式启用的真实仓库验收使用调用者的配置。"""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import _bootstrap


REAL_MODULES = {'test_research_workflow_real': 'QUANT_WORKFLOW_REAL_TEST',
                'test_workbench_real': 'QUANT_WORKBENCH_REAL_TEST'}


class ProjectLoader(unittest.TestLoader):
    def __init__(self):
        super().__init__()
        self.real = unittest.TestSuite()

    def loadTestsFromModule(self, module, *, pattern=None):
        tests = super().loadTestsFromModule(module, pattern=pattern)
        flag = REAL_MODULES.get(module.__name__)
        if flag and os.getenv(flag) == '1':
            self.real.addTests(tests)
            return self.suiteClass()
        return tests


def run(patterns=None):
    root = _bootstrap.PROJECT_ROOT
    sys.path.insert(0, str(root))
    scratch = root / '.tmp'
    scratch.mkdir(exist_ok=True)
    original_directory = Path.cwd()
    previous_tempdir = tempfile.tempdir
    loader = ProjectLoader()
    runner = unittest.TextTestRunner(verbosity=2)
    # 较短的隔离路径也能容纳 Windows 上带有两段 SHA-256 的凭据夹具。
    with tempfile.TemporaryDirectory(prefix='t', dir=scratch) as directory:
        work = Path(directory)
        config = work / 'settings.toml'
        workbench = work / 'workbench'
        config.write_text('[paths]\ndata_root=' + json.dumps((work / 'data').as_posix()), encoding='utf-8')
        try:
            tempfile.tempdir = str(work)
            os.chdir(work)
            with patch.dict(os.environ, {'QUANT_CONFIG': str(config), 'QUANT_WORKBENCH_DIR': str(workbench)}):
                os.environ.pop('QUANT_DATA_ROOT', None)
                suite = unittest.TestSuite()
                for pattern in patterns or ["test*.py"]:
                    previous_live_count = loader.real.countTestCases()
                    tests = loader.discover(str(root / 'tests'), pattern=pattern)
                    if not tests.countTestCases() and loader.real.countTestCases() == previous_live_count:
                        raise ValueError(f"测试文件未匹配 {pattern}")
                    suite.addTests(tests)
                synthetic = runner.run(suite) if suite.countTestCases() else None
            live = runner.run(loader.real) if loader.real.countTestCases() else None
        finally:
            os.chdir(original_directory)
            tempfile.tempdir = previous_tempdir
    return (synthetic is None or synthetic.wasSuccessful()) and (live is None or live.wasSuccessful())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pattern", action="append", help="仅运行匹配的测试文件，保留临时库隔离")
    raise SystemExit(0 if run(parser.parse_args().pattern) else 1)
