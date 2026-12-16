"""固定公告元数据样本。plan/verify 只读，run 必须显式 --write。"""

import json

import _bootstrap  # noqa: F401

from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.notice_evidence import plan, run, verify


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "run", "verify"))
    parser.add_argument("--stage", choices=("csmar", "st"))
    parser.add_argument("--max-calls", type=int)
    parser.add_argument("--receipt-sha256")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    if (args.command == "run") != args.write:
        parser.error("只有 run 需要并允许 --write")
    if args.command == "verify":
        if args.stage is not None or args.max_calls is not None:
            parser.error("verify 只复核已有回执")
        result = verify(load_settings(), args.receipt_sha256)
    else:
        if args.receipt_sha256 is not None:
            parser.error("只有 verify 接受回执哈希")
        options = dict(stage=args.stage or "csmar", max_calls=args.max_calls)
        result = (
            run(load_settings(), write=True, **options) if args.write else plan(load_settings(), **options)
        )
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    return 2 if result["status"] == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
