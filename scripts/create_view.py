"""原 create_view：在内存创建查询视图，绝不替换持久数据库视图。"""

import argparse
import _bootstrap  # noqa: F401
from quant_core.config import load_settings
from quant_core.storage import preview_daily


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config")
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args()
    settings = load_settings(args.config)
    print("内存视图预览；来源:", settings.legacy_daily)
    print(preview_daily(settings.legacy_daily, args.limit).to_string(index=False))


if __name__ == "__main__":
    main()
