"""复核封存的低成交额观察榜与事后开盘证据。默认只读，不生成交易指令。"""

import json

import _bootstrap  # noqa: F401

from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.premarket_observations import run


def main():
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["audit"], nargs="?", default="audit")
    parser.add_argument("--write", action="store_true", help="仅写入独立的不可变复核报告")
    args = parser.parse_args()
    print(json.dumps(run(load_settings(), write=args.write), ensure_ascii=False, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
