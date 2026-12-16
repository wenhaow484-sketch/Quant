"""只读重放固定 15:00 缺笔试点。仅 --write 写独立的不可变见证报告。"""

import json

import _bootstrap  # noqa: F401

from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.minute_close_witness import run


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("audit",), nargs="?", default="audit")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    print(json.dumps(run(load_settings(), write=args.write), ensure_ascii=False, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
