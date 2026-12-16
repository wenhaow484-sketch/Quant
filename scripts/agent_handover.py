"""只读查看交接表和负责人。明确接任或卸任时才写入本机任次。"""

import argparse
from io import TextIOWrapper
import os
from pathlib import Path
import subprocess
import sys

import _bootstrap  # noqa: F401
from quant_core.agent_handover import coordinate, pending_tasks, read_term, session_owner
from quant_core.config import PROJECT_ROOT, workbench_dir


def registry() -> Path:
    trees = subprocess.check_output(["git", "worktree", "list", "--porcelain", "-z"], cwd=PROJECT_ROOT)
    first = trees.split(b"\0", 1)[0].decode("utf-8").removeprefix("worktree ")
    if Path(first).resolve() != PROJECT_ROOT:
        raise ValueError("请回到 git worktree list 的第一项主工作树核对交接")
    base = workbench_dir()
    if base != PROJECT_ROOT / ".quant-workbench":
        raise ValueError("当前工作区重定向，请在主工作树默认本机工作区核对任次")
    directory = base / "management"
    if directory.resolve() != directory:
        raise ValueError("交接登记目录有重定向，请先核对")
    return directory


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "action", nargs="?", default="status", choices=("status", "check", "takeover", "release")
    )
    parser.add_argument("--expect", type=int, help="刚核对过的任次，初始为 0")
    parser.add_argument("--write", action="store_true", help="明确登记接任或卸任")
    args = parser.parse_args(argv)
    if args.write != (args.action in {"takeover", "release"}):
        parser.error("只有 takeover、release 需要且必须传入 --write")
    if (args.action == "status") != (args.expect is None):
        parser.error("除 status 外，均应传入 --expect 任次")
    try:
        directory = registry()
        thread = os.environ.get("CODEX_THREAD_ID")
        docs = PROJECT_ROOT / "docs" / "management"
        # 表格有误时仍能查明当前负责人，但不能静默换任或把坏表当成任务已清空。
        pending = pending_tasks(docs) if args.write else []
        term = (
            read_term(directory)
            if args.action == "status"
            else coordinate(directory, args.action, args.expect, thread)
        )
        owner = "空缺" if not term.owner else "本会话" if session_owner(thread) == term.owner else "其他会话"
        print(f"主 Agent 任次 {term.number} · {owner} · {term.since or '尚未登记'}")
        if not thread:
            print("当前环境没有会话标识，只能查看状态")
        if args.action == "status":
            pending = pending_tasks(docs)
        if args.action in {"status", "takeover"}:
            print("接任必读 docs/management/USER_PREFERENCES.md。偏好变化先记为待确认，用户确认后才转为硬约束。")
            print(
                "主 Agent 保留用户选择的推理强度。子 Agent 和已授权的工作聊天按阶段分档，见 docs/management/MASTER.md#派活分档"
            )
        if args.action != "check":
            print(f"未关闭 {len(pending)} 项 · 交接页 docs/management/HANDOVER.md")
            for row in pending:
                print(row)
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"交接核对失败，{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    # Windows 重定向的默认编码可能是 GBK，工具端按 UTF-8 读取。
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, TextIOWrapper):
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
