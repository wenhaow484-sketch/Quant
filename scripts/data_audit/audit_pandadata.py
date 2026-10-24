"""PandaData小样本审计CLI；默认只打印计划，--write才创建新报告。"""

import argparse
import getpass
import json
from pathlib import Path
import os
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _bootstrap

from quant_core.data_quality.pandadata_audit import run_audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config")
    parser.add_argument("--write", action="store_true", help="创建独立报告目录，拒绝覆盖")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="认证并查询两个样本及少量历史名单")
    mode.add_argument("--replay", help="只读重放某次报告的raw响应，验证SHA256，不查询网络")
    parser.add_argument("--retry-errors", action="store_true", help="与--replay同用，仅重新认证/重试失败调用；多日期名单拆成单日")
    parser.add_argument("--prompt-credentials", action="store_true", help="在本机终端安全输入；不写凭据文件")
    parser.add_argument("--start", default="2021-01-01")
    parser.add_argument("--end")
    parser.add_argument("--schema", help="经审阅的字段映射JSON；未核验字段保持null")
    args = parser.parse_args()
    if args.retry_errors and (not args.replay or not args.write):
        parser.error("--retry-errors 须与 --replay 和 --write 同用")
    if args.prompt_credentials:
        if not args.live or not args.write or not sys.stdin.isatty():
            parser.error("安全输入须在本机交互终端与 --live --write 同用")
        os.environ["PANDA_DATA_USERNAME"] = getpass.getpass("PandaData 用户名（不回显）: ")
        os.environ["PANDA_DATA_PASSWORD"] = getpass.getpass("PandaData 密码（不回显）: ")
    try:
        result = run_audit(config_path=args.config, live=args.live, write=args.write, start=args.start, end=args.end,
                           schema_path=args.schema, replay=args.replay, retry_errors=args.retry_errors)
    except Exception as exc:
        # 配置文件错误也不打印原文，避免 TOML 的错误上下文泄漏凭据。
        print(json.dumps({"status": "ERROR", "category": "configuration_or_output_error", "exception_type": type(exc).__name__}))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 2 if result.get("unresolved_api_errors") or result.get("analysis_errors") else 0


if __name__ == "__main__":
    raise SystemExit(main())
