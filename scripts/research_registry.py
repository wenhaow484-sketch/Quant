"""核对或重建正式研究登记。只有 import-existing 读取旧工作区的完成状态。"""

import argparse
import json

import _bootstrap  # noqa: F401
from quant_core.config import load_settings
from quant_core.experiments import catalog, trends
from quant_core.infra.cli import parse_command


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "verify", "rebuild", "import-existing", "replay"))
    parser.add_argument("--run", help="新机制登记的原始实验编号，仅用于显式重放")
    args = parse_command(parser, read_only=("status", "verify"))
    settings = load_settings()
    if args.action == "replay":
        if not args.run:
            parser.error("重放必须给出 --run")
        from quant_core.experiments.worker import reproduce

        print(json.dumps(reproduce(settings, args.run), ensure_ascii=False))
        return
    if args.run:
        parser.error("--run 仅用于 replay")
    if args.action == "status":
        from collections import Counter

        items = catalog.records(settings)
        print(
            json.dumps(
                dict(
                    count=len(items),
                    families=Counter(i["family"] for i in items),
                    levels=Counter(i["level"] for i in items),
                )
            )
        )
        return
    if args.action == "import-existing":
        print(json.dumps(catalog.import_completed(settings)), flush=True)
        print(json.dumps(catalog.import_capacity(settings)), flush=True)
        print(json.dumps(trends.import_existing(settings)), flush=True)
    print(json.dumps(catalog.audit(settings, publish=args.action != "verify"), ensure_ascii=False))


if __name__ == "__main__":
    main()
