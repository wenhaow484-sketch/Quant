"""只读复核历史财务、盘后估值与收益标签的衔接，输出 JSON 摘要。"""

import argparse
import json
import sys

import _bootstrap
from quant_core.config import load_settings
from quant_core.financial_bridge import audit_financial_bridge


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--through", required=True, help="截止收盘日 YYYY-MM-DD")
    parser.add_argument("--anchor-month", default="2026-10", help="冻结财务和历史日线末月 YYYY-MM")
    args = parser.parse_args()
    report = audit_financial_bridge(load_settings(), through=args.through, anchor_month=args.anchor_month)
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
