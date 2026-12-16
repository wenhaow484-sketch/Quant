"""显式生成只读工作台的月／日覆盖索引。只读取既有冻结发布。"""

import argparse
import json
import _bootstrap
from quant_core.infra.cli import parse_command
from quant_core.config import load_settings
from quant_core.workbench_quality import build

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', choices=('v7', 'target_recovery_v1'), default='v7')
    if parse_command(parser).version == 'target_recovery_v1':
        from quant_core.workbench_recovery_quality import build
    print(json.dumps(build(load_settings())))
