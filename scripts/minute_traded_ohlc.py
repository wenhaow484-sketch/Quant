"""核对分钟差异报告，生成独立的有成交分钟日四价。默认只读，不改正式分钟数据。"""

import json

import _bootstrap
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.minute_traded_ohlc import derive


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("--report-sha256", required=True, help="完整分钟差异范围报告的 SHA-256")
    parser.add_argument("--config")
    parser.add_argument("--details", action="store_true", help="同时输出逐证券日两种口径的原值、派生值及隔离原因")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--write", action="store_true", help="仅写入独立历史聚合版本，重复执行先核对已存版本")
    action.add_argument("--verify", action="store_true", help="只读复核已存版本，缺版本或原件变动将失败")
    args = parser.parse_args(argv)
    result = derive(load_settings(args.config), args.report_sha256, write=args.write, verify=args.verify,
                    details=args.details)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
