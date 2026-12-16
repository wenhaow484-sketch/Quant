"""核对监控页证据版本。默认只读，另存时显式指定版本与清单校验值。"""
import json

import _bootstrap
from quant_core import collection_evidence as evidence
from quant_core import collection_receipts
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    for key in evidence.PATHS:
        parser.add_argument("--" + key, nargs=2, metavar=("VERSION", "MANIFEST_SHA256"))
    for key in collection_receipts.LOCATIONS:
        parser.add_argument("--" + key, nargs=2 if key == "intraday" else 1, metavar="SHA256")
    parser.add_argument("--boards", action="store_true", help="只读重算板块快照并附上回执")
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    pins = {k: evidence.as_ref(k, *getattr(args, k)) for k in evidence.PATHS if getattr(args, k)}
    for key in collection_receipts.LOCATIONS:
        if values := getattr(args, key):
            pins[key] = collection_receipts.reference(key, values[-1], parent=values[0] if len(values) == 2 else None)
    if bool(pins or args.boards) != args.write:
        parser.error("发布须指定至少一项证据和 --write。查看当前版本请省略参数。")
    settings = load_settings()
    result = (evidence.publish(settings, pins, boards=args.boards) if args.write
              else evidence.status(settings))
    print(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
