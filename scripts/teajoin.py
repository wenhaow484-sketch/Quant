"""检查本机中转配置，或向 TeaJoin 试取已知龙虎榜样本。"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.teajoin import LHB_FIELDS, configured_token, lhb_rows, probe


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=["check", "probe", "query"],
        help="check 只读配置，probe 试两项接口，query 按日期查询",
    )
    parser.add_argument("--config", help="项目 TOML 配置文件")
    parser.add_argument("--method", choices=LHB_FIELDS)
    parser.add_argument("--day")
    parser.add_argument("--symbol")
    parser.add_argument(
        "--write",
        action="store_true",
        help="显式授权向 TeaJoin 发送真实外网请求（首次使用未激活 Key 会立即开始计算有效期）",
    )
    args = parser.parse_args()
    try:
        token = configured_token(args.config)
        if args.action == "check":
            print("已配置 TeaJoin Key" if token else "尚未填写 TeaJoin Key")
        elif args.action == "probe":
            if not args.write:
                parser.exit(2, "probe 会发起真实外部请求并可能激活 Key 有效期，请显式传入 --write 确认\n")
            print(json.dumps(probe(token), ensure_ascii=False, indent=2))
        else:
            if not (args.method and args.day):
                parser.error("query 需要 --method 与 --day，可选 --symbol")
            if not args.write:
                parser.exit(2, "query 会发起真实外部请求并消耗套餐额度，请显式传入 --write 确认\n")
            rows = lhb_rows(token, args.method, args.day, args.symbol)
            print(
                json.dumps(
                    {
                        "method": args.method,
                        "rows": len(rows),
                        "at_documented_row_limit": len(rows) >= 10000,
                        "data": rows,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
    except (ValueError, OSError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
