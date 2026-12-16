"""本地复核已登记分钟差异。默认只读，--write 另存逐日台账和汇总。绝不放行或替换原分钟线。"""

from calendar import monthrange
from datetime import date
import json

import _bootstrap
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.minute_conflicts import audit


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--month", help="YYYY-MM")
    scope.add_argument("--from", dest="start", help="YYYY-MM-DD")
    parser.add_argument("--through", help="YYYY-MM-DD，与 --from 配合")
    parser.add_argument("--max-days", type=int, help="本次最多复核几个新登记日，重复执行 --write 自动续跑")
    parser.add_argument("--details", action="store_true", help="在标准输出附逐证券日原值和建议值")
    parser.add_argument("--write", action="store_true", help="只在独立报告目录写入不可覆盖的新版本")
    parser.add_argument("--config")
    args = parser.parse_args(argv)
    if bool(args.through) != bool(args.start):
        parser.error("须单用 --month 或同时指定 --from 和 --through")
    if args.month is not None:
        try:
            first = date.fromisoformat(args.month + "-01")
            args.start = first.isoformat()
            args.through = first.replace(day=monthrange(first.year, first.month)[1]).isoformat()
        except ValueError:
            parser.error("月份格式为 YYYY-MM")
    result = audit(load_settings(args.config), args.start, args.through,
                   write=args.write, max_days=args.max_days, details=args.details)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
