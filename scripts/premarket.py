"""默认只读。check --write 保存本地通知，cycle --write 另限当日三笔状态请求。"""
import json
import sys

import _bootstrap
from quant_core import premarket_review
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "status", "cycle"), nargs="?", default="check")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    if args.action == "status" and args.write:
        parser.error("status 只读，不能附加 --write")
    settings = load_settings()
    if args.action == "status":
        value = premarket_review.status(settings)
    elif args.action == "cycle":
        value = premarket_review.cycle(settings, write=args.write)
    else:
        value = premarket_review.run(settings, write=args.write)
    print(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2))
    return 0 if value and value.get("executable") is True and not value.get("stale") else 2


if __name__ == "__main__":
    raise SystemExit(main())
