"""显式生成只读工作台的月／日覆盖索引。只读取既有冻结发布。"""

import json
import _bootstrap
from quant_core.config import load_settings
from quant_core.workbench_quality import build

if __name__ == '__main__':
    print(json.dumps(build(load_settings())))
