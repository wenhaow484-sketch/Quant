"""仓库级防错护栏测试：把高频口头规范下沉为 CI 自动化门禁（棘轮模式：只减不增，新增零容忍）。"""

from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from quant_core import lhb_quality, opening_auction, schemas
from quant_core.config import PROJECT_ROOT, workbench_dir
from quant_core.locking import LockHeldError, catalog_lock_path, exclusive_catalog_lock

# 历史存量白名单（棘轮上限）：允许随重构逐步删减，严禁新增任何文件。
LEGACY_UI_DUCKDB_ALLOWLIST = frozenset(
    {
        "data.py",
        "early_financial_inputs.py",
        "lab_results.py",
        "market_factor_research.py",
        "market_factor_sources.py",
        "mining_evidence.py",
        "minute_quality.py",
        "report_sources.py",
        "research_views.py",
        "security_day.py",
    }
)
LEGACY_SRC_PYARROW_ALLOWLIST = frozenset(
    {
        "mining_panel.py",
        "rank_exit_extension.py",
        "rank_factor_extension.py",
    }
)
LEGACY_SCRIPT_PYARROW_ALLOWLIST = frozenset({"rank_factor_accounts.py"})
LEGACY_SRC_REQUESTS_ALLOWLIST = frozenset(
    {
        "financial_balance_originals.py",
        "financial_exchange_directory.py",
        "financial_exploration_audit.py",
        "financial_filing_campaign.py",
        "financial_publication_index.py",
        "financial_repair_issuance.py",
        "financial_repair_originals.py",
        "http_guard.py",
        "ifind_auction_job.py",
        "lhb_exchange.py",
        "ml_complete_filings.py",
        "ml_complete_index.py",
        "ml_coverage_filings.py",
        "ml_disclosure_directory.py",
        "ml_disclosure_filings.py",
        "teajoin.py",
    }
)
LEGACY_SCRIPT_REQUESTS_ALLOWLIST = frozenset({"financial_filing_sample.py"})

PERSONAL_DRIVE_PATTERN = re.compile(r"""(?<![A-Za-z0-9_])[C-Zc-z]:[/\\](?:Users[/\\]|quant_database(?![A-Za-z0-9_]))""")


def _files_importing(folder: Path, module_prefix: str) -> set[str]:
    found: set[str] = set()
    for path in sorted(folder.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any(a.name == module_prefix or a.name.startswith(module_prefix + ".") for a in node.names):
                    found.add(path.name)
                    break
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module == module_prefix or node.module.startswith(module_prefix + "."):
                    found.add(path.name)
                    break
    return found


class RepoGuardrailsTests(unittest.TestCase):
    def test_no_hardcoded_personal_paths_in_active_code(self):
        offenders: list[str] = []
        for sub in ("src/quant_core", "scripts", "ui"):
            for path in sorted((PROJECT_ROOT / sub).glob("*.py")):
                text = path.read_text(encoding="utf-8")
                if PERSONAL_DRIVE_PATTERN.search(text):
                    offenders.append(path.relative_to(PROJECT_ROOT).as_posix())
        self.assertEqual(offenders, [], f"活动代码中发现硬编码个人绝对路径: {offenders}")

    def test_ui_duckdb_import_ratchet(self):
        actual = _files_importing(PROJECT_ROOT / "ui", "duckdb")
        new_violations = sorted(actual - LEGACY_UI_DUCKDB_ALLOWLIST)
        self.assertEqual(
            new_violations,
            [],
            f"禁止新增 ui/ 直接导入 duckdb（请统一走 quant_core.data_api 或只读服务层）: {new_violations}",
        )

    def test_pyarrow_import_ratchet(self):
        src_actual = _files_importing(PROJECT_ROOT / "src" / "quant_core", "pyarrow")
        script_actual = _files_importing(PROJECT_ROOT / "scripts", "pyarrow")
        self.assertEqual(
            sorted(src_actual - LEGACY_SRC_PYARROW_ALLOWLIST),
            [],
            "禁止新增 src/ 导入 pyarrow（与 pandadata NumPy 1.26 冲突，请使用 DuckDB read_parquet）",
        )
        self.assertEqual(
            sorted(script_actual - LEGACY_SCRIPT_PYARROW_ALLOWLIST),
            [],
            "禁止新增 scripts/ 导入 pyarrow（请使用 DuckDB read_parquet）",
        )

    def test_raw_requests_import_ratchet(self):
        src_actual = _files_importing(PROJECT_ROOT / "src" / "quant_core", "requests")
        script_actual = _files_importing(PROJECT_ROOT / "scripts", "requests")
        self.assertEqual(
            sorted(src_actual - LEGACY_SRC_REQUESTS_ALLOWLIST),
            [],
            "新增外部网络请求须经 quant_core.http_guard / provider，禁止裸调 requests",
        )
        self.assertEqual(
            sorted(script_actual - LEGACY_SCRIPT_REQUESTS_ALLOWLIST),
            [],
            "禁止在 scripts/ 新增裸 requests 调用",
        )

    def test_schema_registry_matches_live_code_definitions(self):
        self.assertEqual(
            schemas.SCHEMAS["opening_auction_base"].duckdb_types,
            opening_auction.SCHEMA,
        )
        for table_name in ("lhb_events", "lhb_seats", "lhb_coverage"):
            self.assertEqual(
                schemas.SCHEMAS[table_name].duckdb_types,
                lhb_quality.SCHEMAS[table_name],
                f"{table_name} 在 schemas.py 与 lhb_quality.py 中的定义漂移",
            )

    def test_cold_start_docs_stay_compact_and_glossary_exists(self):
        cold_start_files = [
            PROJECT_ROOT / "AGENTS.md",
            PROJECT_ROOT / "docs" / "PROJECT_STATE.md",
            PROJECT_ROOT / "docs" / "glossary.md",
        ]
        for path in cold_start_files:
            self.assertTrue(path.is_file(), f"缺少冷启动核心文档: {path.name}")
        total_bytes = sum(path.stat().st_size for path in cold_start_files)
        self.assertLessEqual(
            total_bytes,
            24 * 1024,
            f"冷启动必读文档总计 {total_bytes} 字节超过 24 KiB 预算，请将历史流水账归档至 docs/changelog/",
        )

    def test_workbench_dir_isolates_tests_while_preserving_explicit_patches(self):
        with TemporaryDirectory() as tmp:
            custom_env = Path(tmp) / "env_wb"
            custom_root = Path(tmp) / "patched_project"
            with patch.dict(os.environ, {"QUANT_WORKBENCH_DIR": str(custom_env)}):
                self.assertEqual(workbench_dir(PROJECT_ROOT), custom_env.resolve())
                self.assertEqual(workbench_dir(custom_root), (custom_root / ".quant-workbench").resolve())

    def test_catalog_lock_multiprocess_mutual_exclusion_and_release(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "sample_catalog.duckdb"
            self.assertEqual(catalog_lock_path(db_path), Path(tmp) / "sample_catalog.catalog.lock")
            script = (
                "import pathlib, sys\n"
                f"sys.path.insert(0, {str(PROJECT_ROOT / 'src')!r})\n"
                "from quant_core.locking import LockHeldError, exclusive_catalog_lock\n"
                f"p = pathlib.Path({str(db_path)!r})\n"
                "try:\n"
                "    with exclusive_catalog_lock(p, timeout=0.05):\n"
                "        pass\n"
                "    sys.exit(0)\n"
                "except LockHeldError:\n"
                "    sys.exit(42)\n"
            )
            with exclusive_catalog_lock(db_path, timeout=0.5):
                blocked = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
                self.assertEqual(blocked.returncode, 42, f"跨进程写锁未互斥: {blocked.stderr}")
            released = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)
            self.assertEqual(released.returncode, 0, f"锁释放后子进程仍无法获取: {released.stderr}")
            with exclusive_catalog_lock(db_path, timeout=0.5):
                with self.assertRaises(LockHeldError):
                    with exclusive_catalog_lock(db_path, timeout=0.0):
                        self.fail("重复加锁未阻断")


if __name__ == "__main__":
    unittest.main()
