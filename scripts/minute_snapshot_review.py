"""三例分钟争议快照复核。plan 与 verify 只读。每个已核计划最多发出一次收费请求。"""

import json

import _bootstrap
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.minute_snapshot_review_run import run, verify


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "run", "verify"))
    parser.add_argument("--config")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--plan-sha256")
    parser.add_argument("--receipt-sha256")
    args = parser.parse_args(argv)
    if ((args.command == "run") != args.write or args.write != (args.plan_sha256 is not None)
            or (args.command == "verify") != (args.receipt_sha256 is not None)):
        parser.error("run 必须传 --write 和 --plan-sha256，verify 必须传 --receipt-sha256")
    settings = load_settings(args.config)
    if args.command == "verify":
        out = verify(settings, args.receipt_sha256)
    else:
        out = run(settings, write=args.write, plan_sha256=args.plan_sha256)
    print(json.dumps(out, ensure_ascii=False, allow_nan=False))
    return 2 if out["status"] == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
