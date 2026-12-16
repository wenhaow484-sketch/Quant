"""Q-018 历史标签复核。默认只读，取回或独立发布必须显式 --write。"""

import argparse
import json
import sys

import _bootstrap
from quant_core.config import load_settings
from quant_core.label_witness import plan_witness
from quant_core.label_witness_fetch import fetch_witness
from quant_core.label_witness_build import build_witness


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("plan", allow_abbrev=False, help="只读核对固定范围和检查点")
    fetch = commands.add_parser("fetch", allow_abbrev=False, help="只收固定缺口的单批后复权见证")
    fetch.add_argument("--write", action="store_true", required=True)
    fetch.add_argument(
        "--max-calls", type=int, choices=range(1, 15), default=1, help="本轮业务请求上限，默认仅一批"
    )
    fetch.add_argument("--retry-failed", action="store_true", help="明确允许重试未收到回执的失败或中断批次")
    build = commands.add_parser("build", allow_abbrev=False, help="全部收到后核验，默认不写")
    build.add_argument("--write", action="store_true", help="只创建独立历史评价版本")
    args = vars(parser.parse_args())
    command = args.pop("command")
    result = {"fetch": fetch_witness, "build": build_witness, "plan": plan_witness}[command](
        load_settings(), **args
    )
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    return 2 if result.get("blocked") or result.get("stopped") else 0


if __name__ == "__main__":
    raise SystemExit(main())
