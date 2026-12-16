"""按冻结信号日核对分钟异常与候选名单的重叠。计划、状态、回放均只读。"""

import json

import _bootstrap  # noqa: F401
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core import premarket_signal_quality as quality


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "run", "verify", "status"))
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--receipt-sha256")
    parser.add_argument("--config")
    args = parser.parse_args(argv)
    if ((args.command == "run") != args.write
            or (args.command == "verify") != (args.receipt_sha256 is not None)):
        parser.error("仅 run 需要 --write，只有 verify 指定 --receipt-sha256")
    settings = load_settings(args.config)
    report = (quality.status(settings) if args.command == "status" else
              quality.run(settings, write=args.write, receipt_sha256=args.receipt_sha256))
    print(json.dumps(report, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
