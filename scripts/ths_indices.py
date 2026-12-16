"""同花顺指数目录、盘后发布与独立历史回补。只读命令不调用供应商。"""
import json
import sys

import _bootstrap
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core import ths_index_job as job, ths_index_store as store
from quant_core.config import load_settings


def show(value):
    print(json.dumps(value, ensure_ascii=False, allow_nan=False, default=str), flush=True)


def parser():
    p = ExplicitArgumentParser(description=__doc__)
    p.add_argument("--config")
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("discover", "directory-anchors", "plan", "coverage", "sync", "update", "status", "validate"):
        cmd = sub.add_parser(name)
        if name == "validate":
            cmd.add_argument("--domain", help="仅复核指定发布域，如 quotes")
        if name in ("discover", "directory-anchors", "sync", "update"):
            cmd.add_argument("--write", action="store_true", required=True)
        if name in ("discover", "update"):
            cmd.add_argument("--day")
        if name in ("discover", "directory-anchors"):
            cmd.add_argument("--queued-basic", type=int, default=0)
        if name in ("plan", "coverage", "sync", "directory-anchors"):
            cmd.add_argument("--start", default=job.MODERN_START)
            cmd.add_argument("--end")
        if name in ("sync", "plan", "coverage", "update"):
            cmd.add_argument("--wind", action="store_true", help="单独处理大盘风向")
            cmd.add_argument("--codes", nargs="+", default=[])
        if name in ("sync", "update"):
            cmd.add_argument("--max-requests", type=int)
            cmd.add_argument("--retry-missing", action="store_true")
            cmd.add_argument("--recheck-prices", action="store_true", help="只重查缺行或价格未通过的指数日")
            cmd.add_argument("--queued-market", type=int, default=0)
    from quant_core import ths_index_amounts, ths_index_members
    ths_index_members.add_commands(sub)
    ths_index_amounts.add_commands(sub)
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    settings = load_settings(args.config)
    if args.command == "status":
        show(store.status(settings))
    elif args.command == "validate":
        result = store.validate(settings, args.domain)
        show(result)
        return 0 if result["integrity"] == "verified" else 2
    elif args.command in ("plan", "coverage"):
        end = args.end or job.latest_closed_day(settings)
        inspect = job.plan if args.command == "plan" else job.coverage
        show(inspect(settings, args.start, end, wind=args.wind, codes=args.codes))
    elif args.command in ("discover", "directory-anchors", "sync", "update"):
        from quant_core.ths_index_provider import ThsIndexProvider
        with ThsIndexProvider() as provider:
            if args.command == "discover":
                show(job.discover(settings, provider, args.day or job.latest_closed_day(settings), args.queued_basic))
            elif args.command == "directory-anchors":
                show(job.discover_anchors(settings, provider, args.start, args.end or job.latest_closed_day(settings),
                                          progress=show, queued_reserve=args.queued_basic))
            else:
                if args.command == "update":
                    start = end = args.day or job.latest_closed_day(settings)
                else:
                    start, end = args.start, args.end or job.latest_closed_day(settings)
                result = job.sync(settings, provider, start, end, wind=args.wind, codes=args.codes,
                                  max_requests=args.max_requests, queued_reserve=args.queued_market,
                                  retry_missing=args.retry_missing, price_gaps_only=args.recheck_prices, progress=show)
                show(result)
                return 0 if result["status"] in ("processed", "no_exchange_session") else 3
    elif args.command == "amounts":
        from quant_core import ths_index_amounts
        result = ths_index_amounts.run_command(args, settings)
        show(result)
        return 0 if result["status"] == "processed" else 3
    else:
        from quant_core import ths_index_members
        result = ths_index_members.run_command(args, settings)
        if isinstance(result, int):
            return result
        show(result)
        if args.command in ("members", "breadth"):
            return 0 if result["status"] == "complete" else 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
