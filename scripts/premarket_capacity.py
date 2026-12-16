"""冻结研究的历史一手竞价核对。默认只读，无当日行情、下单或收益计算。"""

import json

import _bootstrap  # noqa: F401

from quant_core import premarket_capacity as capacity
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "run", "verify"), nargs="?", default="plan")
    parser.add_argument("--write", action="store_true", help="仅新增独立不可变核对回执")
    parser.add_argument("--receipt-sha256", help="外部保存的核对回执文件 SHA-256")
    args = parser.parse_args(argv)
    if args.write != (args.command == "run") or (args.receipt_sha256 is not None) != (
        args.command == "verify"
    ):
        parser.error("仅接受 plan、run --write 或 verify --receipt-sha256 SHA256")
    settings = load_settings()
    if args.command == "plan":
        result = capacity.plan(settings)
    elif args.command == "run":
        result = capacity.run(settings, write=args.write)
    else:
        result = capacity.verify(settings, args.receipt_sha256)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
