"""将四层运行时补丁链（V9 + pilot + annual + target_recovery）物化为单层不可变财务 Mart。"""

from __future__ import annotations

import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.config import load_settings
from quant_core.financial_canonical import latest_release, materialize


def main() -> int:
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["status", "materialize"])
    parser.add_argument("--months", nargs="*", help="仅物化指定月份（YYYY-MM），默认全量")
    parser.add_argument("--write", action="store_true", help="显式确认写入 mart/financial_canonical_v10")
    args = parser.parse_args()

    settings = load_settings()
    if args.action == "status":
        rel = latest_release(settings)
        if not rel:
            print(json.dumps({"status": "尚未物化 financial_canonical_v10"}, ensure_ascii=False, indent=2))
            return 0
        print(json.dumps({"statistics": rel["statistics"], "release": rel["release"]}, ensure_ascii=False, indent=2))
        return 0

    if not args.write:
        parser.exit(2, "materialize 会向 mart/financial_canonical_v10 写入物化分区，请显式传入 --write\n")
    result = materialize(settings, months=args.months)
    print(json.dumps({"statistics": result["statistics"], "release": result["release"]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
