"""只读复算龙虎榜原始回执并区分完整、缺失及待核事件。结果仅输出到标准输出。"""

import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quant_core.config import load_settings
from quant_core.infra.cli import ExplicitArgumentParser
from quant_core.lhb_collect import START
from quant_core.lhb_history_review import review


def main(argv=None):
    parser = ExplicitArgumentParser(description=__doc__)
    parser.add_argument("--config")
    parser.add_argument("--start", default=START)
    parser.add_argument("--end", required=True)
    parser.add_argument("--detail", action="store_true", help="包括逐日状态、问题事件和原始回执索引")
    args = parser.parse_args(argv)
    return review(load_settings(args.config), first=args.start, last=args.end, detail=args.detail)


if __name__ == "__main__":
    print(json.dumps(main(), ensure_ascii=False, allow_nan=False, indent=2))
