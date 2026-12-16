"""隔离验证接任、旧窗口失效与交接记录，绝不操作真实负责人。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from quant_core import agent_handover as lead
from quant_core.config import PROJECT_ROOT
from scripts import agent_handover as cli


SEPARATOR = "|---|---|---|---|---|---|\n"
TASKS = "| 编号 | 状态 | 目标 | 负责人 | 范围 | 下一步 |\n" + SEPARATOR
REVIEW = "| 编号 | 日期 | 结论 | 验收人 | 依据 | 限制 |\n" + SEPARATOR
TASK = "| Q-003 | 进行中 | 交接 | 主 Agent | 文档 | 补齐测试 |\n"
PASS = "| Q-003 | 2026-12-15 | 通过 | 主 Agent | 实测 | 隔离 |\n"


class HandoverTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.registry = self.root / ".quant-workbench" / "management"
        self.docs = self.root / "docs" / "management"
        self.docs.mkdir(parents=True)
        self.board(TASKS + TASK)

    def board(self, tasks, reviews=REVIEW):
        (self.docs / "TASKS.md").write_text(tasks, encoding="utf-8")
        (self.docs / "ACCEPTANCE.md").write_text(reviews, encoding="utf-8")

    def call(self, *args, thread="test-window-a"):
        output = StringIO()
        with (
            patch.object(cli, "PROJECT_ROOT", self.root),
            patch.object(cli, "registry", return_value=self.registry),
            patch.dict(os.environ, {"CODEX_THREAD_ID": thread}),
            redirect_stdout(output),
            redirect_stderr(output),
        ):
            code = cli.main(list(args))
        return code, output.getvalue()

    def test_read_only_by_default_and_explicit_writes_only(self):
        code, text = self.call()
        self.assertEqual(code, 0)
        self.assertIn("空缺", text)
        self.assertIn("补齐测试", text)
        for args in [
            ["takeover", "--expect", "0"],
            ["takeover", "--write"],
            ["takeover", "--expect", "0", "--wri"],
            ["status", "--write"],
            ["release", "--expect", "0"],
            ["check", "--expect", "0", "--write"],
        ]:
            with self.subTest(args=args), self.assertRaises(SystemExit) as raised:
                self.call(*args)
            self.assertEqual(raised.exception.code, 2)
        self.assertEqual(self.call("takeover", "--expect", "0", "--write", thread="")[0], 1)
        self.assertFalse(self.registry.exists())

    def test_takeover_invalidates_old_window_and_protects_history(self):
        self.assertEqual(self.call("takeover", "--expect", "0", "--write")[0], 0)
        first = self.registry / "lead-00000001.json"
        original = first.read_bytes()
        self.assertNotIn(b"test-window-a", original)
        self.assertEqual(self.call("takeover", "--expect", "1", "--write")[0], 0)
        self.assertEqual(self.call("check", "--expect", "1")[0], 0)
        b = "test-window-b"
        self.assertIn("其他会话", self.call("status", thread=b)[1])
        self.assertEqual(self.call("release", "--expect", "1", "--write", thread=b)[0], 1)
        self.assertEqual(self.call("takeover", "--expect", "1", "--write", thread=b)[0], 0)
        self.assertEqual(self.call("check", "--expect", "1")[0], 1)
        self.assertEqual(self.call("check", "--expect", "2")[0], 1)
        self.assertEqual(self.call("takeover", "--expect", "1", "--write")[0], 1)
        self.assertEqual(self.call("check", "--expect", "2", thread=b)[0], 0)
        self.assertEqual(self.call("release", "--expect", "2", "--write", thread=b)[0], 0)
        self.assertIn("任次 3 · 空缺", self.call()[1])
        self.assertEqual(first.read_bytes(), original)

    def test_effort_policy_follows_handover_without_setting_a_leader_default(self):
        for args, thread in [
            (["status"], "reader"),
            (["takeover", "--expect", "0", "--write"], "initial"),
            (["takeover", "--expect", "1", "--write"], "successor"),
        ]:
            code, result = self.call(*args, thread=thread)
            self.assertEqual(code, 0)
            self.assertIn("主 Agent 保留用户选择", result)
            self.assertIn("docs/management/USER_PREFERENCES.md", result)
            self.assertIn("待确认", result)
            self.assertIn("docs/management/MASTER.md#派活分档", result)
        self.assertEqual(lead.read_term(self.registry).number, 2)
        for entry in self.registry.glob("lead-*.json"):
            self.assertEqual(set(json.loads(entry.read_text(encoding="utf-8"))), {"number", "owner", "since"})
        manual = (PROJECT_ROOT / "docs/management/MASTER.md").read_text(encoding="utf-8")
        self.assertIn("## 派活分档", manual)
        self.assertIn(
            "management/MASTER.md#派活分档", (PROJECT_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        )
        for setting in ("reasoning_effort", "thinking", "persistent"):
            self.assertIn(setting, manual)

    def test_simultaneous_registration_has_only_one_winner(self):
        barrier = Barrier(2, timeout=10)
        publish = lead.json_new

        def together(path, state):
            barrier.wait()
            publish(path, state)

        def apply(thread):
            try:
                return lead.coordinate(self.registry, "takeover", 0, thread)
            except ValueError as error:
                self.assertIn("其他会话已先", str(error))
                return None

        with patch.object(lead, "json_new", together), ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(apply, ("a", "b")))
        self.assertEqual([r for r in results if r], [lead.read_term(self.registry)])
        self.assertEqual(len(list(self.registry.iterdir())), 1)

    def test_malformed_or_missing_term_does_not_reset_authority(self):
        self.registry.mkdir(parents=True)
        broken = self.registry / "lead-00000002.json"
        broken.write_text("{}", encoding="utf-8")
        self.assertEqual(self.call("takeover", "--expect", "0", "--write")[0], 1)
        self.assertEqual(list(self.registry.iterdir()), [broken])
        (self.registry / "lead-00000001.json").write_text("{}", encoding="utf-8")
        self.assertEqual(self.call("takeover", "--expect", "2", "--write")[0], 1)
        self.assertEqual(broken.read_bytes(), b"{}")

    def test_secondary_worktrees_and_redirects_cannot_register(self):
        for tree, base in [(self.root / "other", self.registry.parent), (self.root, self.root / "elsewhere")]:
            with (
                patch.object(cli, "PROJECT_ROOT", self.root),
                patch.object(cli, "workbench_dir", return_value=base),
                patch.object(cli.subprocess, "check_output", return_value=f"worktree {tree}\0".encode()),
                self.assertRaises(ValueError),
            ):
                cli.registry()

    def test_open_tasks_remain_visible_and_closure_requires_latest_review(self):
        for state in ("受阻", "暂停", "待验收", "返工"):
            self.board(TASKS + TASK.replace("进行中", state))
            self.assertIn(state, lead.pending_tasks(self.docs)[0])
        closed = TASKS + TASK.replace("进行中", "已验收")
        for review in (REVIEW, REVIEW + PASS + PASS.replace("通过", "退回")):
            self.board(closed, review)
            with self.assertRaisesRegex(ValueError, "最终验收"):
                lead.pending_tasks(self.docs)
        self.board(closed, REVIEW + PASS)
        self.assertEqual(lead.pending_tasks(self.docs), [])
        self.board(closed.replace("已验收", "已取消"), REVIEW + PASS.replace("通过", "取消"))
        self.assertEqual(lead.pending_tasks(self.docs), [])

    def test_invalid_tables_fail_instead_of_hiding_pending_work(self):
        for tasks in (
            TASKS + TASK + TASK,
            TASKS + TASK.replace("进行中", "未知"),
            TASKS.replace(SEPARATOR, "") + TASK,
            TASKS + TASK[1:],
            TASKS + TASK[:-2],
            TASKS + TASK.replace("交接 |", ""),
            TASKS + "\n" + TASK,
        ):
            with self.subTest(tasks=tasks):
                self.board(tasks)
                self.assertEqual(self.call("takeover", "--expect", "0", "--write")[0], 1)
                self.assertFalse(self.registry.exists())
        self.board(TASKS, REVIEW + PASS)
        with self.assertRaisesRegex(ValueError, "缺少任务"):
            lead.pending_tasks(self.docs)

    def test_repository_entry_points_and_live_board(self):
        docs = PROJECT_ROOT / "docs" / "management"
        lead.pending_tasks(docs)
        index = (PROJECT_ROOT / "docs/INDEX.md").read_text(encoding="utf-8")
        for entry in ("AGENTS.md", "docs/PROJECT_STATE.md"):
            self.assertIn("management/HANDOVER.md", (PROJECT_ROOT / entry).read_text(encoding="utf-8"))
        for name in ("MASTER", "HANDOVER", "TASKS", "ACCEPTANCE", "DECISIONS", "USER_PREFERENCES"):
            path = docs / f"{name}.md"
            self.assertIn(f"(management/{name}.md)", index)
            for link in re.findall(r"\]\(([^)#]+)", path.read_text(encoding="utf-8")):
                if "://" not in link:
                    self.assertTrue((docs / link).is_file(), f"{name} 缺少 {link}")

    def test_broken_board_keeps_owner_visible_but_blocks_transfer(self):
        self.assertEqual(self.call("takeover", "--expect", "0", "--write")[0], 0)
        self.board(TASKS.replace(SEPARATOR, "") + TASK)
        code, result = self.call("status")
        self.assertEqual(code, 1)
        self.assertIn("任次 1 · 本会话", result)
        self.assertNotIn("未关闭 0 项", result)
        self.assertEqual(self.call("check", "--expect", "1")[0], 0)
        self.assertEqual(self.call("takeover", "--expect", "1", "--write", thread="b")[0], 1)
        self.assertEqual(lead.read_term(self.registry).number, 1)
