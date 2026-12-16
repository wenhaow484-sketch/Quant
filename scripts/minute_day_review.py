"""仅做 2026-12-15 两只普通分钟的离线证据回放。独立历史报告没有交易或研究准入。"""

import json

import _bootstrap
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.minute_day_review import run


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "run", "verify"))
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--manifest-sha256")
    parser.add_argument("--config")
    args = parser.parse_args(argv)
    if args.write != (args.command == "run") or (args.manifest_sha256 is not None) != (
        args.command == "verify"
    ):
        parser.error("仅 run 必须显式传入 --write，仅 verify 必须传入 --manifest-sha256")
    report = run(load_settings(args.config), write=args.write, manifest_sha256=args.manifest_sha256)
    print(json.dumps(report, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
