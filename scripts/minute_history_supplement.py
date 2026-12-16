"""另存首段新增历史的普通分钟观察和差异清单。仅 publish --write 写入独立版本。"""

import json

import _bootstrap  # noqa: F401
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core import minute_history_supplement as evidence


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "publish", "verify"))
    parser.add_argument("--config")
    parser.add_argument("--version")
    parser.add_argument("--manifest-sha256")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    if (
        (args.command == "publish") != args.write
        or args.write != (args.version is not None)
        or (args.command == "verify") != (args.manifest_sha256 is not None)
    ):
        parser.error("仅 publish 使用 --version 和 --write。仅 verify 使用 --manifest-sha256。")
    result = evidence.run(
        load_settings(args.config), write=args.write, version=args.version, manifest=args.manifest_sha256
    )
    print(json.dumps(result, allow_nan=False, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
