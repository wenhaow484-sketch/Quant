"""原 lesson01：只读验证现有数据库连接。"""

import argparse
import json
import _bootstrap  # noqa: F401
from quant_core.config import load_settings
from quant_core.storage import inspect_database


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config")
    args = parser.parse_args()
    settings = load_settings(args.config)
    print(json.dumps({"database": str(settings.database), "mode": "read_only", "objects": inspect_database(settings.database)}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
