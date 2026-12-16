"""校验冻结基线以前的新增分钟。plan、verify、status 只读，run 只写独立报告。"""

import json
import sys

import _bootstrap  # noqa: F401
from quant_core import minute_history_review as audit
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.infra.locking import LockHeldError


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "run", "verify", "status"))
    parser.add_argument("--config")
    parser.add_argument("--from", dest="start")
    parser.add_argument("--plan-sha256")
    parser.add_argument("--receipt-sha256")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    if ((args.command == "run") != args.write
            or args.write != (args.plan_sha256 is not None)
            or (args.command == "verify") != (args.receipt_sha256 is not None)
            or (args.write and not args.start)
            or (args.start and args.command not in ("plan", "run"))):
        parser.error("run 必须指定 --from、--plan-sha256 和 --write。verify 仅指定 --receipt-sha256。")
    settings = load_settings(args.config)
    try:
        if args.command == "status":
            result = audit.status(settings) or dict(status="not_reviewed")
        elif args.command == "plan":
            result = audit.plan(settings, args.start)
        else:
            result = audit.review(settings, start=args.start, write=args.write, plan_sha256=args.plan_sha256,
                                  receipt_sha256=args.receipt_sha256)
    except (ValueError, FileNotFoundError, LockHeldError) as exc:
        reason = str(exc) if str(exc).startswith("minute_history_") else type(exc).__name__
        result = dict(status="blocked", reason=reason)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return 2 if result["status"] == "blocked" else 0


if __name__ == "__main__":
    sys.exit(main())
