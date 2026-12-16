"""离线回放 21 个证券日的分钟归属差异。仅 run --write 允许按计划请求快照。"""

import json

import _bootstrap
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.minute_boundary_run import run, verify


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "run", "verify"))
    parser.add_argument("--config")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--max-steps", type=int, choices=range(1, 22), help="默认 1，每证券日仅 1 窗，首试固定 1")
    parser.add_argument("--plan-sha256")
    parser.add_argument("--receipt-sha256")
    args = parser.parse_args(argv)
    if ((args.command == "run") != args.write or args.write != (args.plan_sha256 is not None)
            or (args.command == "verify") != (args.receipt_sha256 is not None)
            or (args.command == "verify" and args.max_steps is not None)):
        parser.error("run 需要 --write 和 --plan-sha256，verify 仅按 --receipt-sha256 回读")
    settings = load_settings(args.config)
    if args.command == "verify":
        result = verify(settings, args.receipt_sha256)
    else:
        result = run(settings, write=args.write, plan_sha256=args.plan_sha256, max_steps=args.max_steps or 1)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return 2 if result["status"] == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
