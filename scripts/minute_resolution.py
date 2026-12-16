"""逐日回放分钟与独立日行情证据。默认只读，完整外证才能另存，不修改原日线或分钟。"""

import json

import _bootstrap
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.minute_resolution import resolve


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True, help="历史日聚合版本号")
    parser.add_argument("--manifest-sha256", required=True, help="该版本 manifest.json 文件 SHA-256")
    parser.add_argument("--receipt-sha256", required=True, help="同版 iFinD 日行情及笔数交叉核验回执 SHA-256")
    parser.add_argument("--config")
    parser.add_argument("--write", action="store_true", help="仅发布独立历史证据，未完成的范围会被拒绝")
    parser.add_argument("--details", action="store_true", help="输出逐证券日证据、差额与原状态")
    args = vars(parser.parse_args(argv))
    result = resolve(load_settings(args.pop("config")), **args)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
