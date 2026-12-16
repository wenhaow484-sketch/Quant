"""Collect and inspect the published iFinD daily opening-auction table."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.config import load_settings
from quant_core.ifind_auction_job import END, START, job_path, run
from quant_core.opening_auction import provisional_count, read_auction, releases


def main():
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run", "status", "query", "after-close", "publish-history", "publish-review",
                                           "collect-free-review", "publish-free-review", "collect-gap-review",
                                           "publish-gap-review", "collect-screen-review", "publish-screen-review",
                                           "publish-enterprise-volume", "publish-screen-provisional"))
    parser.add_argument("--start", default=START)
    parser.add_argument("--through", default=END)
    parser.add_argument("--day")
    parser.add_argument("--symbol")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--max-days", type=int)
    parser.add_argument("--wait", action="store_true")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--stage-day", action="append", default=[])
    args = parser.parse_args()
    settings = load_settings()
    if args.command == "after-close":
        if not args.write:
            parser.error("after-close requires --write")
        from quant_core.auction_after_close import run as after_close
        from quant_core.ifind_auction_job import ServiceError
        try:
            result = after_close(settings)
        except ServiceError as exc:
            parser.exit(1, f"iFinD {exc.category} ({exc.code})\n")
        print(json.dumps(result, ensure_ascii=False, default=str), flush=True)
        if result.get("failures"):
            parser.exit(2, "部分竞价日期采集失败，请查看逐日原因。\n")
        if result["waiting_for_daily"]:
            parser.exit(2, "等待名单中的盘后日线；发布后重新运行即可接续。\n")
        return
    if args.command == "publish-screen-provisional":
        if not args.write:
            parser.error("publish-screen-provisional requires --write")
        from quant_core.auction_screen_provisional import publish
        print(json.dumps(publish(settings),ensure_ascii=False),flush=True)
        return
    if args.command == "publish-enterprise-volume":
        if not args.write or not 1 <= args.workers <= 6:
            parser.error("publish-enterprise-volume requires --write and 1 to 6 workers")
        from quant_core.auction_enterprise_publish import publish
        report = publish(settings, args.workers)
        print(json.dumps({k:report[k] for k in ("added","cumulative","counts","usable","expected") if k in report},
                         ensure_ascii=False),flush=True)
        return
    if args.command == "collect-screen-review":
        if not args.write or not 1 <= args.workers <= 4:
            parser.error("collect-screen-review requires --write and 1 to 4 workers")
        from quant_core.auction_screen_review import collect
        result = collect(settings, args.workers)
    elif args.command == "publish-screen-review":
        if not args.write or not 1 <= args.workers <= 8:
            parser.error("publish-screen-review requires --write and 1 to 8 offline workers")
        from quant_core.auction_screen_publish import publish
        result = publish(settings, args.workers)
    elif args.command == "collect-gap-review":
        if not args.write or not 1 <= args.workers <= 4:
            parser.error("collect-gap-review requires --write and 1 to 4 workers")
        from quant_core.auction_gap_review import collect, collect_alias
        result = collect(settings, args.workers)
        result["historical_code"] = collect_alias(settings)
    elif args.command == "publish-gap-review":
        if not args.write or not 1 <= args.workers <= 8:
            parser.error("publish-gap-review requires --write and 1 to 8 offline workers")
        from quant_core.auction_gap_publish import publish
        result = publish(settings, args.workers)
    elif args.command == "collect-free-review":
        if not args.write or not 1 <= args.workers <= 4:
            parser.error("collect-free-review requires --write and 1 to 4 workers")
        from quant_core.auction_free_capture import collect
        result = collect(settings,args.workers)
    elif args.command == "publish-free-review":
        if not args.write or not 1 <= args.workers <= 8:
            parser.error("publish-free-review requires --write and 1 to 8 offline workers")
        from quant_core.auction_free_publish import publish
        result = publish(settings,args.workers)
    elif args.command == "publish-review":
        if not args.write or not 1 <= args.workers <= 8:
            parser.error("publish-review requires --write and 1 to 8 offline workers")
        from quant_core.auction_named_review import publish_named_review
        result = publish_named_review(settings, args.workers)
    elif args.command == "publish-history":
        if not args.write or not 1 <= args.workers <= 8:
            parser.error("publish-history requires --write and 1 to 8 offline workers")
        from quant_core.auction_history_publish import publish_history
        result = publish_history(settings,args.workers,stage_days=args.stage_day)
    elif args.command == "run":
        if not args.write or (args.max_days is not None and args.max_days <= 0):
            parser.error("run requires --write and a positive --max-days if supplied")
        result = run(settings, args.start, args.through, wait=args.wait, max_days=args.max_days)
    else:
        entries = releases(settings)
        if args.command == "query":
            if not args.day:
                parser.error("query requires --day")
            entry = entries.get(args.day)
            result = read_auction(settings, entry["ref"], args.symbol, args.limit,screen_ref=entry.get("screen_ref")) if entry else []
        else:
            dates = sorted(d for d in entries if args.start <= d <= args.through)
            state = job_path(settings, args.start, args.through) / "run.json"
            result = dict(days=len(dates), first=dates[0] if dates else None, last=dates[-1] if dates else None,
                          **{k:sum(entries[d][k] for d in dates) for k in ("expected","traded","no_trade","flagged")},
                          job=json.loads(state.read_bytes()) if state.is_file() else {})
            if dates and entries[dates[0]].get("screen_ref"):
                result["screen_provisional"]=provisional_count(settings,dates[0],dates[-1])
                result["available"]=result["traded"]+result["no_trade"]+result["screen_provisional"]
                result["unavailable"]=result["expected"]-result["available"]
    if sys.stdout is not None:
        print(json.dumps(result, default=str, ensure_ascii=False))


if __name__ == "__main__":
    main()
