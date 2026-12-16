"""盘前研究登记与候选审计。默认只读，拒绝推算未验证收益。"""
import json

import _bootstrap
from quant_core import premarket_study as study
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("register", "audit", "status"))
    parser.add_argument("--registration", help="已冻结假设的清单 SHA-256")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    if (args.command == "audit") != (args.registration is not None) or args.command == "status" and args.write:
        parser.error("audit 需要登记清单，status 仅只读。")
    settings = load_settings()
    if args.command == "register":
        report = study.register(settings, write=args.write)
    elif args.command == "audit":
        report = study.audit(settings, args.registration, write=args.write)
    else:
        report = study.status(settings)
    print(json.dumps(report, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
