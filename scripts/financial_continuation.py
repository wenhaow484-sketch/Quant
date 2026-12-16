"""五项财务指标的历史核算与差异复核。默认只读，独立登记需 publish --write。"""

import json

import _bootstrap  # noqa: F401  项目脚本统一设定 src 路径
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser, parse_command


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("audit", "publish", "status"), nargs="?", default="audit")
    parser.add_argument("--through", help="要求与估值复核截止日一致，默认取登记日期")
    args = parse_command(parser, read_only=("audit", "status"), argv=argv)
    from quant_core import financial_continuation as fc

    settings = load_settings()
    if args.action == "status":
        result = fc.status(settings)
        if args.through and (not result or result["through"] != args.through):
            parser.error("当前登记日期与指定日期不符")
    elif args.action == "publish":
        result = fc.publish(settings, through=args.through)
    else:
        result = fc.audit(settings, through=args.through)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
