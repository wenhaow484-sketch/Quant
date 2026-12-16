"""当日沪深盘前状态观察。不会生成交易指令。"""

import json

import _bootstrap  # noqa: F401
from quant_core import premarket_state
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser, parse_command


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", default="plan", choices=("plan", "run", "status"))
    parser.add_argument("--day", help="YYYY-MM-DD，run 仅允许北京时间当天")
    args = parse_command(parser, read_only=("plan", "status"), argv=argv)
    if args.action == "run":
        result = premarket_state.run(load_settings(), day=args.day, write=True)
    else:
        operation = premarket_state.plan if args.action == "plan" else premarket_state.status
        result = operation(load_settings(), day=args.day)
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 2 if args.action == "run" and result["status"] != "early_observation_only" else 0


if __name__ == "__main__":
    raise SystemExit(main())
