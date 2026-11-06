"""仅在隔离临时目录运行新系统 unittest，不访问真实 API。"""
import tempfile
import unittest
import sys
import _bootstrap

if __name__ == "__main__":
    sys.path.insert(0, str(_bootstrap.PROJECT_ROOT))  # ui/ lives at the repository root
    scratch = _bootstrap.PROJECT_ROOT / ".tmp/tests_v2"
    scratch.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(scratch)
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.discover(str(_bootstrap.PROJECT_ROOT / "tests")))
    raise SystemExit(0 if result.wasSuccessful() else 1)
