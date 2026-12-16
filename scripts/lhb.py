"""沪深龙虎榜的回补、只读查询与验收。写入须显式指定 --write。"""

from contextlib import ExitStack
from datetime import date
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.config import load_settings
from quant_core.infra.artifacts import utc_now
from quant_core.lhb_collect import (
    Collector,
    END,
    RATE,
    START,
    available_captures,
    collect_history,
    folder,
    plan,
    run_pilot,
    session,
)
from quant_core.infra.publication import update_pointer


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=(
            "plan",
            "update-day",
            "pilot",
            "run",
            "capture",
            "publish",
            "recheck",
            "audit-exchanges",
            "status",
            "query",
            "verify",
        ),
    )
    parser.add_argument("--start", type=lambda s: date.fromisoformat(s).isoformat())
    parser.add_argument("--end", type=lambda s: date.fromisoformat(s).isoformat())
    parser.add_argument("--day")
    parser.add_argument("--symbol")
    parser.add_argument("--config")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--refresh", action="store_true", help="重新取该区间，保留旧版")
    parser.add_argument("--no-wait", action="store_true", help="限额时保留断点并返回")
    args = parser.parse_args(argv)
    if args.command != "query":
        args.start = args.start or START
        args.end = args.end or END
    settings = load_settings(args.config)
    if (
        args.command != "verify"
        and (args.command in ("run", "pilot", "capture", "publish", "recheck", "audit-exchanges", "update-day"))
        != args.write
    ) or (args.refresh and args.command != "run"):
        parser.error("collection/publication require --write; --refresh is only valid with run")
    if args.command == "update-day":
        if not args.day:
            parser.error("update-day requires --day YYYY-MM-DD")
        from quant_core.lhb_daily import update_day

        return update_day(settings, date.fromisoformat(args.day).isoformat())
    if args.command == "plan":
        p = plan(settings, args.start, args.end)
        return dict(
            first=min(p["days"]),
            last=max(p["days"]),
            sessions=len(p["days"]),
            expected_initial_business_requests=2 * len(p["days"]),
        )
    if args.command in ("status", "query", "verify"):
        from quant_core.lhb_catalog import verify, save_verification, status, query

        if args.command == "status":
            return status(settings)
        if args.command == "verify":
            return (save_verification if args.write else verify)(settings, args.start, args.end)
        if not (args.day or args.symbol):
            parser.error("query requires --day or --symbol")
        return query(settings, day=args.day, symbol=args.symbol, first=args.start, last=args.end)
    if args.command == "audit-exchanges":
        from quant_core.lhb_exchange import compare

        return compare(settings)
    if args.command == "publish":
        from quant_core.lhb_catalog import publish_month, status

        p = plan(settings, args.start, args.end)
        for month, ref in available_captures(settings, p):
            result = publish_month(settings, month, ref)
            print(month, result, flush=True)
        return status(settings)
    with session(settings), ExitStack() as stack:
        collector = Collector(settings, stack, wait=not args.no_wait)
        p = plan(settings, args.start, args.end, write=True)
        try:
            if args.command == "pilot" or (
                args.command in ("capture", "run") and not (folder(settings) / "pilot.json").is_file()
            ):
                trial = plan(settings, START, END, write=True)
                r = run_pilot(settings, collector, trial)
                if args.command == "pilot":
                    return dict(days=len(r["days"]), projected_wire_bytes=r["projected_wire_bytes"])
            from quant_core.lhb_recheck import recheck

            if args.command == "recheck":
                return dict(reviewed_days=recheck(settings, p, collector))
            for month, ref in collect_history(settings, p, collector, refresh=args.refresh):
                if args.command == "capture":
                    print(month, "captured", flush=True)
                    continue
                from quant_core.lhb_catalog import publish_month

                stats = publish_month(settings, month, ref)
                print(month, json.dumps(stats, ensure_ascii=True), flush=True)
            if args.command == "run":
                from quant_core.lhb_catalog import save_verification

                recheck(settings, p, collector)
                checked = save_verification(settings, args.start, args.end)
                if checked["missing_interface_days"]:
                    raise ValueError("lhb_history_receipts_missing_after_run")
            phase = "raw_captured" if args.command == "capture" else "collection_verified"
            update_pointer(
                folder(settings) / "run.json",
                dict(phase=phase, updated_at=utc_now(), first=args.start, last=args.end),
            )
            if args.command == "capture":
                return dict(phase=phase, sessions=len(p["days"]))
            from quant_core.lhb_catalog import status

            return status(settings)
        except Exception as exc:
            if getattr(exc, "category", None) not in RATE | {"supplier_daily_limit"}:
                update_pointer(
                    folder(settings) / "run.json",
                    dict(
                        phase="interrupted",
                        updated_at=utc_now(),
                        error_type=type(exc).__name__,
                        reason=getattr(exc, "category", None),
                    ),
                )
            raise


if __name__ == "__main__":
    print(json.dumps(main(), ensure_ascii=True, default=str, indent=2))
