"""沪深 A 股普通与后复权 1 分钟。plan/status/preflight/query 只读，run --write 续补冻结区间。"""

import json
import sys

import _bootstrap
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.config import load_settings
from quant_core.data_api import read_minute
from quant_core.minute_job import END, START, describe, job_folder, preflight, run, status
from quant_core.provider import ProviderError


def main():
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=("plan", "run", "preflight", "status", "query", "capacity", "history-check", "verify", "reconcile-billing", "settle-timeouts", "derive-post")
    )
    parser.add_argument("--from", dest="start")
    parser.add_argument("--through")
    parser.add_argument("--require-complete", action="store_true", help="逐日逐股验收原生普通、后复权及普通量额，有缺口时返回非零")
    parser.add_argument("--config")
    parser.add_argument("--batch-size", type=int, default=512)
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--wait", action="store_true", help="按当前接口所属的模块额度续跑")
    parser.add_argument(
        "--retry-failed", action="store_true", help="另存本轮重试记录，重查存在请求失败的验收日"
    )
    parser.add_argument("--max-days", type=int, help="本次最多验收几个新交易日，完整计划仍保留")
    parser.add_argument("--adjustment", choices=("plain", "post", "coverage", "post_derived"), default="plain")
    parser.add_argument("--symbol")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--billing", action="store_true", help="附加今日分钟、日线及其他请求的用量")
    parser.add_argument("--billing-day", help="供应商后台读数对应的北京时间日期")
    parser.add_argument("--reported-g", type=float, help="后台分钟模块当日已用 G")
    parser.add_argument("--reported-calls", type=int, help="后台分钟模块当日已用次数")
    parser.add_argument(
        "--inventory", action="store_true", help="按回执盘点已取待核、从未取数的日期和通过的独立证券"
    )
    args = parser.parse_args()
    if args.require_complete and (args.command != "run" or not args.start or not args.through):
        parser.error("--require-complete 用于 run，须明确 --from 和 --through")
    args.start = args.start or START
    args.through = args.through or END
    if args.max_days is not None and args.max_days < 1:
        parser.error("--max-days 应为正数")
    if args.command in ("run", "history-check") and not args.write:
        parser.error("实际采集需要 --write")
    if args.command == "derive-post" and (not args.write or args.start != args.through):
        parser.error("推算发布需要 --write，并把 --from 和 --through 设为同一已核验的缺口交易日")
    if args.command == "settle-timeouts" and not args.billing_day:
        parser.error("核实分钟超时请求需要 --billing-day YYYY-MM-DD")
    if args.command == "reconcile-billing" and (not args.write or None in (args.billing_day, args.reported_g, args.reported_calls)):
        parser.error("校准需要 --write、--billing-day、--reported-g 和 --reported-calls")
    try:
        settings = load_settings(args.config)
        if args.command == "derive-post":
            from quant_core.minute_derived import publish_derived
            result = publish_derived(settings, args.start)
        elif args.command == "settle-timeouts":
            from quant_core.minute_settlement import settle_minute_timeouts
            result = settle_minute_timeouts(settings, job_folder(settings, args.start, args.through, args.batch_size),
                                           args.billing_day, write=args.write)
        elif args.command == "preflight":
            result = preflight(settings, args.start, args.through, args.batch_size, retry_failed=args.retry_failed)
        elif args.command == "run":
            runner = run
            if args.require_complete:
                from quant_core.minute_acceptance import strict_run
                runner = strict_run
            result = runner(
                settings,
                args.start,
                args.through,
                args.batch_size,
                wait=args.wait,
                max_days=args.max_days,
                retry_failed=args.retry_failed,
            )
            if result.get("phase") in ("finished", "finished_with_gaps") and result.get("report"):
                from quant_core.minute_completion import retire_windows_job

                retire_windows_job()
        elif args.command == "reconcile-billing":
            from quant_core.minute_evidence import reconcile_legacy_billing

            result = reconcile_legacy_billing(settings, args.billing_day, args.reported_g, args.reported_calls)
        elif args.command == "verify":
            from quant_core.minute_evidence import verify_published
            from quant_core.infra.publication import write_object
            from quant_core.minute_source import KIND

            result = verify_published(settings, args.start, args.through)
            if args.write:
                result["evidence"] = write_object(settings, settings.reports / KIND / "readback", result)
            result.pop("days")
        elif args.command == "query":
            import warnings

            with warnings.catch_warnings():
                warnings.filterwarnings("ignore", message=r"read_minute\(", category=UserWarning)
                frame = read_minute(settings, day_from=args.start, day_to=args.through, adjustment=args.adjustment,
                                    symbol=args.symbol, limit=args.limit)
            print(f"分钟查询已返回 {len(frame):,} / {frame.attrs['total_rows']:,} 行", file=sys.stderr)
            result = frame.astype(object).where(frame.notna(), None).to_dict("records")
        elif args.command in ("capacity", "history-check"):
            from quant_core.minute_evidence import historical_samples, measurements
            from quant_core.infra.publication import update_pointer, write_object
            from quant_core.infra.publication import PublicationReader

            folder = job_folder(settings, args.start, args.through, args.batch_size)
            plan = PublicationReader(settings).json(json.loads((folder / "plan.json").read_bytes()))
            if args.command == "history-check":
                result = historical_samples(settings, folder, plan)
            else:
                result = measurements(settings, plan)
                if args.write:
                    ref = write_object(settings, folder / "measurements", result)
                    update_pointer(folder / "capacity.json", ref)
                result.pop("per_day_pool")
        else:
            func = describe if args.command == "plan" else status
            result = func(settings, args.start, args.through, args.batch_size)
        if args.billing and isinstance(result, dict):
            from quant_core.minute_evidence import billing_today

            result["billing_by_module"] = billing_today(settings)
        if args.command == "status" and args.inventory:
            from quant_core.minute_evidence import historical_comparison, inventory
            from quant_core.minute_catalog import partitions
            from quant_core.infra.publication import PublicationReader

            folder = job_folder(settings, args.start, args.through, args.batch_size)
            plan = PublicationReader(settings).json(json.loads((folder / "plan.json").read_bytes()))
            result["inventory"] = inventory(settings, plan, partitions(settings, args.start, args.through))
            result["history_checks"] = historical_comparison(settings, folder)
        if args.command == "status" and args.write:
            from quant_core.infra.artifacts import utc_now
            from quant_core.infra.publication import update_pointer, write_object

            folder = job_folder(settings, args.start, args.through, args.batch_size)
            result["as_of"] = utc_now()
            ref = write_object(settings, folder / "progress_reports", result)
            update_pointer(folder / "progress.json", ref)
            result["progress_reference"] = ref
        print(json.dumps(result, ensure_ascii=True, default=str, allow_nan=False))
        if args.command in ("run", "preflight") and result.get("phase") in {
            "needs_review", "prior_publication_preserved", "waiting_for_service", "waiting_for_close", "waiting_quota",
        }:
            return 2
        return 2 if args.require_complete and not result["complete"] else 0
    except ProviderError as exc:
        print(json.dumps({"status": "interrupted", "category": exc.category}))
        return 2
    except Exception as exc:
        if isinstance(exc, RuntimeError) and str(exc) == "另一个写入进程持有此锁":
            print(json.dumps({"status": "writer_busy", "scope": "existing_local_writer"}))
            return 2
        # Emit only local source locations, never vendor response text or credential-bearing config.
        import traceback

        print(
            json.dumps(
                {
                    "status": "interrupted",
                    "type": type(exc).__name__,
                    "location": [
                        f"{f.name}:{f.lineno}" for f in traceback.extract_tb(exc.__traceback__)[-4:]
                    ],
                }
            )
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
