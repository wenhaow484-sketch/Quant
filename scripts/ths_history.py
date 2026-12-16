"""独立核验和限量续补同花顺历史。默认只读本地状态。"""
from dataclasses import asdict
import json

import _bootstrap
from quant_core import ths_history
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.infra.locking import LockHeldError
from quant_core.ths_history_budget import Limits


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("status", "plan", "run"), nargs="?", default="status")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--only", choices=ths_history.OPTIONS, help="单选类别，early_ 表示 2013 至 2019 年")
    for key, value in asdict(Limits()).items():
        parser.add_argument("--" + key.replace("_", "-"), type=int, help=f"默认和上限均为 {value}")
    args = parser.parse_args(argv)
    if args.write != (args.command == "run"):
        parser.error("仅 run 可写，须显式传入 --write")
    options = {k: getattr(args, k) for k in asdict(Limits()) if getattr(args, k) is not None}
    if args.command == "status" and (options or args.only):
        parser.error("查看分项计划请用 plan")
    try:
        Limits(**options).validate()
    except ValueError as exc:
        parser.error(str(exc))
    try:
        settings = load_settings()
        if args.command == "status":
            value = ths_history.status(settings)
        elif args.command == "plan":
            value = ths_history.plan(settings, only=args.only, **options)
        else:
            value = ths_history.run(settings, only=args.only, **options)
    except LockHeldError:
        value = dict(status="blocked", reason="writer_busy")
    except Exception as exc:
        value = dict(status="error", reason=type(exc).__name__)
    print(json.dumps(value, ensure_ascii=False, allow_nan=False), flush=True)
    return 2 if value.get("status") in ("error", "blocked", "quota_reserve", "provider_paused") else 0


if __name__ == "__main__":
    raise SystemExit(main())
