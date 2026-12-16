"""盘后增量、查漏和整月研究归档。status 只读上次核验结果。"""
import json

import _bootstrap
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core import after_close, after_close_audit as audit
from quant_core.config import load_settings
from quant_core.ths_after_close import collect_closed_day


def main():
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run", "status"))
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--retry-only", action="store_true", help="复核及修复，不启动新一批指数历史回填")
    parser.add_argument("--full", action="store_true")
    args = parser.parse_args()
    if (args.command == "run") != args.write or (args.retry_only and not args.write):
        parser.error("run requires --write, status is read only")
    try:
        settings = load_settings()
        result = (after_close.run(settings, collect_closed_day, backfill=not args.retry_only)
                  if args.write else audit.latest(settings))
    except Exception as exc:
        parser.exit(1, "盘后任务未完成 " + after_close.safe_reason(exc) + "\n")
    if not result:
        parser.exit(2, "暂无已核验报告\n")
    if args.full:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(json.dumps({k: result.get(k) for k in ("day", "started", "finished", "admission", "backfill",
                         "signals", "signals_auto_run", "months", "membership", "quotes", "history", "alternate")} | {
            "latest": result["days"].get(result["day"]),
            "calendar": {k: dict(expected=v["expected"], registered=v["registered"], unknown=v["unknown"],
                                 missing=len(v["absent"])) for k, v in result["calendar"].items()},
            "issues": [x for x in result["issues"] if x["category"] not in (audit.HALT, audit.EXPLAINED)]
        }, ensure_ascii=False))
    if not result["admission"].get("ready") or any(x["category"] == audit.RETRY for x in result["issues"]):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
