"""冻结研究输入或重建压实副本。默认只读展示数据集状态。"""

import argparse
import json
from pathlib import Path

import _bootstrap  # noqa: F401
from quant_core import data_api
from quant_core.config import load_settings
from quant_core.datasets.replicas import build
from quant_core.datasets.snapshots import DOMAINS, KIND
from quant_core.infra.cli import parse_command


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="action")
    sub.add_parser("status")
    freeze = sub.add_parser("freeze")
    freeze.add_argument("--output", type=Path, help="省略时按指纹保存在仓库 reports/research_snapshot_v1")
    verify = sub.add_parser("verify", help="只读逐文件核对六域快照，包含分钟大文件")
    verify.add_argument("--snapshot", required=True, type=Path)
    verify.add_argument("--sha256")
    freeze.add_argument("--domain", action="append", choices=DOMAINS)
    compact = sub.add_parser("compact")
    compact.add_argument("--domain", choices=("all", "opening_auction", "ths_indices"), default="all")
    compact.add_argument("--period", help="竞价 YYYY-MM 或年份，指数按整年")
    args = parse_command(p, read_only=("status", "verify", None))
    settings = load_settings()
    if args.action == "freeze":
        snap = data_api.freeze_snapshot(settings, domains=args.domain or DOMAINS)
        path = args.output or (settings.reports / KIND / (snap["sha256"] + ".json"))
        data_api.save_snapshot(snap, path)
        result = dict(sha256=snap["sha256"], domains=list(snap["datasets"]), file=path.name)
    elif args.action == "verify":
        snap = data_api.load_snapshot(args.snapshot, sha256=args.sha256)
        result = data_api.verify_snapshot(snap, settings)
    elif args.action == "compact":
        built = build(
            settings,
            domain=args.domain,
            period=args.period,
            progress=lambda row: print(json.dumps(row), flush=True),
        )
        result = dict(partitions=len(built), new=sum(i["state"] == "verified" for i in built))
    else:
        result = data_api.dataset_inventory(settings)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
