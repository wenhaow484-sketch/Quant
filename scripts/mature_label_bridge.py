"""只读复核旧版缺上下文的报价收益。显式 --write 只发布独立评价表，保留全部旧版与指针。"""

import argparse
import json
import sys

import _bootstrap
from quant_core.config import load_settings
from quant_core.mature_label_bridge import run_mature_label_bridge


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--month", default="2026-10", help="最后一个历史行情月 YYYY-MM")
    parser.add_argument("--through", required=True, help="已收盘且已接收的截止日 YYYY-MM-DD")
    parser.add_argument("--write", action="store_true", help="创建独立的历史评价版本，不更新任何指针")
    answer = run_mature_label_bridge(load_settings(), **vars(parser.parse_args()))
    print(json.dumps(answer, ensure_ascii=False, allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
