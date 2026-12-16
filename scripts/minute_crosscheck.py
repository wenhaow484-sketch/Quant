"""核对历史有成交分钟日四价与 iFinD 不复权日行情及日笔数。plan 只读，run 要求 --write。"""

import json

import _bootstrap  # noqa: F401
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.minute_review_api import crosscheck as run


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "run"))
    parser.add_argument("--version", required=True, help="历史日四价派生版版本号")
    parser.add_argument("--manifest-sha256", required=True, help="相应 manifest.json 文件的 SHA-256")
    parser.add_argument("--config")
    parser.add_argument("--day", help="限定该交易日，默认从新到旧选取尚未核对的日期")
    parser.add_argument("--details", action="store_true")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--max-days", type=int, default=1)
    parser.add_argument("--max-batches", type=int, help="最多几个证券批次，每批同日不超过 100 只")
    parser.add_argument("--max-http", type=int, help="包含业务、额度及认证的物理 HTTP 请求上限")
    for name in ("calls", "cells", "market-cells", "basic-cells", "seconds"):
        parser.add_argument("--max-" + name, type=int)
    args = vars(parser.parse_args(argv))
    if (args.pop("command") == "run") != args["write"]:
        parser.error("plan 只读，run 需要明确 --write")
    settings = load_settings(args.pop("config"))
    report = run(settings, **{k: v for k, v in args.items() if v is not None})
    print(json.dumps(report, allow_nan=False, ensure_ascii=False))
    return 0 if report["status"] in ("plan", "checkpoint", "processed") else 2


if __name__ == "__main__":
    raise SystemExit(main())
