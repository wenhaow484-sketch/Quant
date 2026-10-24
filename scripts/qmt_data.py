"""原 qmt_data：默认说明依赖；--fetch 才查询本地 QMT。"""

import argparse
import _bootstrap  # noqa: F401
from quant_core.qmt import fetch_daily


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--stock", default="600000.SH")
    parser.add_argument("--start", default="20250101")
    parser.add_argument("--end", default="20251231")
    args = parser.parse_args()
    if not args.fetch:
        print("未调用 API。查询需要 xtquant 及运行中的 QMT 终端；准备就绪后使用 --fetch。")
        return
    frame = fetch_daily(args.stock, args.start, args.end)
    print("返回行数:", len(frame))
    print(frame.head().to_string())


if __name__ == "__main__":
    main()
