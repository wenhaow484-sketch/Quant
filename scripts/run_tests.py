"""从任意工作目录运行离线测试，不安装或升级环境。"""

import unittest
import tempfile
import _bootstrap


if __name__ == "__main__":
    # Windows 沙箱的系统临时目录可能不可写；隔离测试数据放在仓库忽略目录。
    test_temp = (_bootstrap.PROJECT_ROOT / ".tmp/tests").resolve()
    if not test_temp.is_relative_to(_bootstrap.PROJECT_ROOT):
        raise RuntimeError("测试临时目录超出项目范围")
    test_temp.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(test_temp)
    suite = unittest.defaultTestLoader.discover(str(_bootstrap.PROJECT_ROOT / "tests"))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
