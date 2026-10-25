"""对显式指定的旧项目备份执行只读核验和临时恢复测试。"""
import argparse
import json
import _bootstrap
from quant_core.maintenance import verify_backup


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--scratch", default=str(_bootstrap.PROJECT_ROOT / ".tmp"))
    args = parser.parse_args()
    try:
        result = verify_backup(args.manifest, args.scratch)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "ERROR", "exception_type": type(exc).__name__}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
