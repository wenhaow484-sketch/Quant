"""独立核查新增历史的两条百万元偏差。仅 run --write 能使用 iFinD，单次最多一笔。"""

import json

import _bootstrap  # noqa: F401
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core import minute_history_extremes as checks


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "run", "verify"))
    parser.add_argument("--config")
    parser.add_argument("--plan-sha256")
    parser.add_argument("--receipt-sha256")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    if (
        (args.command == "run") != args.write
        or args.write != (args.plan_sha256 is not None)
        or (args.command == "verify") != (args.receipt_sha256 is not None)
    ):
        parser.error("run 必须指定 --write 和 --plan-sha256。仅 verify 指定 --receipt-sha256。")
    settings = load_settings(args.config)
    result = (
        checks.verify(settings, args.receipt_sha256)
        if args.command == "verify"
        else checks.run(settings, write=args.write, plan_sha256=args.plan_sha256)
    )
    print(json.dumps(result, allow_nan=False, ensure_ascii=False))
    return 2 if result["status"] == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
