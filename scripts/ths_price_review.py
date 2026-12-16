"""云计算指数现代段价格补证。仅 run --write 在计划匹配时发一笔业务请求。"""

import json

import _bootstrap
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.ths_price_review_run import run, verify


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "run", "verify"))
    parser.add_argument("--day")
    parser.add_argument("--plan-sha256")
    parser.add_argument("--receipt-sha256")
    parser.add_argument("--config")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    write = args.command == "run"
    if (write != args.write or write != (args.day is not None) or write != (args.plan_sha256 is not None)
            or (args.command == "verify") != (args.receipt_sha256 is not None)):
        parser.error("plan 只读，run 需要 --write、--day 和 --plan-sha256，verify 需要 --receipt-sha256")
    settings = load_settings(args.config)
    if args.command == "verify":
        result = verify(settings, args.receipt_sha256)
    else:
        result = run(settings, write=write, plan_sha256=args.plan_sha256, day=args.day)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return 0 if result.get("verified") or result["status"] in ("plan", "candidate") else 2


if __name__ == "__main__":
    raise SystemExit(main())
