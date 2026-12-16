"""快照空报价复核。plan 和 verify 只读，publish 仅发布本地证据，run 最多请求余下两窗。"""

import json

import _bootstrap
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.minute_boundary_followup_run import run, verify


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "publish", "run", "verify"))
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--plan-sha256")
    parser.add_argument("--receipt-sha256")
    parser.add_argument("--config")
    parser.add_argument("--max-steps", type=int, choices=(1, 2))
    args = parser.parse_args(argv)
    if ((args.command in ("publish", "run")) != args.write or args.write != (args.plan_sha256 is not None)
            or (args.command == "verify") != (args.receipt_sha256 is not None)
            or (args.command in ("publish", "verify") and args.max_steps is not None)):
        parser.error("publish 和 run 需要 --write 及 --plan-sha256，verify 仅按 --receipt-sha256 回放")
    settings = load_settings(args.config)
    if args.command == "verify":
        result = verify(settings, args.receipt_sha256)
    else:
        result = run(settings, write=args.write, publish_only=args.command == "publish",
                     plan_sha256=args.plan_sha256, max_steps=args.max_steps or 1)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return 2 if result["status"] == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
