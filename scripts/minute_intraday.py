"""普通分钟与 iFinD 原始分钟按同一时点对照。plan 和 verify 离线只读，run 需要 --write。"""

import json

import _bootstrap  # noqa: F401
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.minute_intraday_run import verify
from quant_core.minute_review_api import intraday as run


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "run", "verify"))
    parser.add_argument("--version", required=True, help="日线复核版本号")
    parser.add_argument("--manifest-sha256", required=True, help="相应清单 SHA-256")
    parser.add_argument("--receipt-sha256", help="离线回读的运行回执 SHA-256")
    parser.add_argument("--config")
    parser.add_argument("--day", help="只选这一天，首次优先单只试验，其次同类反例日")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--max-days", type=int, help="默认 1 日，每日只发一批，最多 80 日")
    parser.add_argument("--max-calls", type=int, help="最多业务调用次数，默认与天数相同")
    parser.add_argument("--max-http", type=int, help="含登录和额度检查的物理 HTTP 请求数")
    parser.add_argument("--max-cells", type=int, help="行情格数上限，最多 672000")
    parser.add_argument("--max-seconds", type=int, help="请求时间窗口，默认 300 秒，最多 600 秒")
    args = vars(parser.parse_args(argv))
    command = args.pop("command")
    if (command == "run") != args.pop("write"):
        parser.error("只有 run 允许写入，并须传入完整的 --write")
    if (command == "verify") != (args["receipt_sha256"] is not None):
        parser.error("只有 verify 接受且需要 --receipt-sha256")
    if command == "verify" and any(v is not None for k, v in args.items() if k == "day" or k.startswith("max_")):
        parser.error("verify 按回执范围回放，不能追加选日或请求选项")
    settings = load_settings(args.pop("config"))
    options = {k: v for k, v in args.items() if v is not None}
    report = verify(settings, **options) if command == "verify" else run(settings, write=command == "run", **options)
    print(json.dumps(report, ensure_ascii=False, allow_nan=False))
    return 0 if report["status"] in ("plan", "checkpoint", "processed", "verified") else 2


if __name__ == "__main__":
    raise SystemExit(main())
