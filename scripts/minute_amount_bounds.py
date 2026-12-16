"""只读计划、独立发布和完整回放普通分钟金额区间检查。"""

import json

import _bootstrap
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.minute_amount_bounds import run


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "run", "verify"))
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--manifest-sha256")
    parser.add_argument("--config")
    args = parser.parse_args(argv)
    if args.write != (args.command == "run") or (args.manifest_sha256 is not None) != (args.command == "verify"):
        parser.error("仅 run 必须传入 --write，verify 需独立清单哈希。")
    result = run(load_settings(args.config), write=args.write, manifest_sha256=args.manifest_sha256)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
