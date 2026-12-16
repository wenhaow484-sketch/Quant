"""只读盘点目录库或同内容 Parquet。恢复演练只允许在一个不存在的隔离目录进行。"""

import argparse
import json
from pathlib import Path

import _bootstrap  # noqa: F401
from quant_core.config import load_settings
from quant_core.infra.cli import parse_command
from quant_core.recovery.audit import duplicate_inventory, inventory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("inventory")
    sub.add_parser("duplicates")
    restore = sub.add_parser("drill")
    restore.add_argument("--output", required=True, type=Path)
    restore.add_argument("--snapshot", required=True, type=Path)
    args = parse_command(parser, read_only=("inventory", "duplicates"))
    settings = load_settings()
    if args.action == "inventory":
        result = inventory(settings)
    elif args.action == "duplicates":
        result = duplicate_inventory(settings)
    else:
        from quant_core.recovery.drill import drill
        from quant_core import data_api

        result = drill(settings, data_api.load_snapshot(args.snapshot), args.output)
    print(json.dumps(result, ensure_ascii=False))
    if args.action == "inventory" and any(g["unreadable"] for g in result["groups"].values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
