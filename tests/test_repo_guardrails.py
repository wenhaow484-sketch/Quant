"""Verify dependency direction, publication safety and generated contracts."""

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
from quant_core.legacy_campaigns import ARCHIVE_COMMANDS
from quant_core.locking import LockHeldError, catalog_lock_path, exclusive_catalog_lock

# 历史存量白名单（棘轮上限）：已清零项永久锁定为 0，严禁回潮。
LEGACY_UI_DUCKDB_ALLOWLIST: frozenset[str] = frozenset()
LEGACY_SRC_PYARROW_ALLOWLIST: frozenset[str] = frozenset()
LEGACY_SCRIPT_PYARROW_ALLOWLIST: frozenset[str] = frozenset()
DEPRECATED_V1_UI_MODULES = frozenset(
    {
        "backtest.py",
        "data.py",
        "presentation.py",
        "research_views.py",
        "workspace.py",
    }
)
LEGACY_SRC_REQUESTS_ALLOWLIST = frozenset(
    {
        "financial_balance_originals.py",
        "financial_exchange_directory.py",
        "financial_exploration_audit.py",
        "financial_filing_campaign.py",
        "financial_publication_index.py",
        "financial_repair_issuance.py",
        "financial_repair_originals.py",
        "infra/http_guard.py",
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

PERSONAL_DRIVE_PATTERN = re.compile(
    r"""(?<![A-Za-z0-9_])[C-Zc-z]:[/\\](?:Users[/\\]|quant_database(?![A-Za-z0-9_]))"""
)


def _files_importing(folder: Path, module_prefix: str) -> set[str]:
    found: set[str] = set()
    for path in sorted(folder.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any(a.name == module_prefix or a.name.startswith(module_prefix + ".") for a in node.names):
                    found.add(path.relative_to(folder).as_posix())
                    break
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module == module_prefix or node.module.startswith(module_prefix + "."):
                    found.add(path.relative_to(folder).as_posix())
                    break
    return found


def _imports(text: str, package: str) -> set[str]:
    from importlib.util import resolve_name

    found = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            found.update(item.name for item in node.names)
        if isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            found.add(base)
            found.update(f"{base}.{item.name}" for item in node.names)
    return found


class RepoGuardrailsTests(unittest.TestCase):
    def test_no_hardcoded_personal_paths_in_active_code(self):
        offenders: list[str] = []
        for sub in ("src/quant_core", "scripts", "ui"):
            for path in sorted((PROJECT_ROOT / sub).rglob("*.py")):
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

    def test_all_schemas_document_columns_keys_and_clocks(self):
        for name, table in schemas.SCHEMAS.items():
            with self.subTest(table=name):
                self.assertTrue(table.pit_clock and table.description)
                self.assertTrue(set(table.primary_key) <= table.column_map.keys())
                self.assertEqual(len(table.column_map), len(table.columns))
                self.assertTrue(all(col.description and col.duckdb_type for col in table.columns))
        self.assertNotIn("security_id", schemas.SCHEMAS["closing_daily"].column_map)
        self.assertIn("security_id", schemas.SCHEMAS["research_daily"].column_map)
        labels = {
            name
            for name in schemas.SCHEMAS["closing_monthly_v1"].column_map
            if name.startswith(("entry_date", "exit_date", "return_"))
        }
        self.assertTrue(labels)
        self.assertTrue(labels.isdisjoint(schemas.SCHEMAS["research_daily"].column_map))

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

    def test_dependency_resolution_covers_relative_imports_and_nested_packages(self):
        self.assertIn("quant_core.lake", _imports("from .. import lake as db", "quant_core.infra"))
        self.assertIn(
            "quant_core.infra.database", _imports("from .database import memory_database", "quant_core.infra")
        )
        self.assertIn("ui.workspace", _imports("from ui import workspace as old", "ui"))

    def test_dependency_direction(self):
        scripts = {p.stem for p in (PROJECT_ROOT / "scripts").glob("*.py")} - {"_bootstrap"}
        violations = []
        for top in ("src/quant_core", "scripts", "ui"):
            for path in (PROJECT_ROOT / top).rglob("*.py"):
                relative = path.relative_to(PROJECT_ROOT).as_posix()
                package = ".".join(path.parent.relative_to(PROJECT_ROOT).parts).removeprefix("src.")
                deps = _imports(path.read_text(encoding="utf-8-sig"), package)
                for dep in deps:
                    first = dep.split(".")[0]
                    if dep.startswith("quant_core.legacy_campaigns.") and not package.startswith(
                        "quant_core.legacy_campaigns"
                    ):
                        entry = dep.split(".")[2]
                        if top != "scripts" or ARCHIVE_COMMANDS.get(entry) != path.stem:
                            violations.append((relative, dep))
                    if top == "src/quant_core" and first in {"ui", "scripts", "streamlit", "legacy_ui"}:
                        violations.append((relative, dep))
                    if (
                        package.startswith("quant_core.infra")
                        and first == "quant_core"
                        and not (dep == "quant_core.infra" or dep.startswith("quant_core.infra."))
                    ):
                        violations.append((relative, dep))
                    if package.startswith("quant_core.datasets") and dep.startswith("quant_core.workbench"):
                        violations.append((relative, dep))
                    if top == "scripts" and (first in scripts or first == "scripts"):
                        violations.append((relative, dep))
                    if top == "ui" and (
                        dep in {"ui." + p[:-3] for p in DEPRECATED_V1_UI_MODULES}
                        or first in {"scripts", "legacy_ui", "duckdb", "subprocess"}
                    ):
                        violations.append((relative, dep))
        self.assertEqual([], sorted(set(violations)))

    def test_widgets_delegate_database_access_and_process_control(self):
        offenders = []
        for path in (PROJECT_ROOT / "ui").rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf8"))):
                if isinstance(node, ast.Call):
                    operation = getattr(node.func, "attr", None)
                    if operation in {
                        "execute",
                        "executemany",
                        "sql",
                        "read_parquet",
                        "glob",
                        "rglob",
                        "iterdir",
                        "Popen",
                    }:
                        offenders.append((path.name, node.lineno, operation))
                elif isinstance(node, ast.ImportFrom) and node.module == "quant_core.workbench_api":
                    for alias in node.names:
                        if alias.name in {"readonly_connection", "query_rows", "query_sql", "query_parquet"}:
                            offenders.append((path.name, node.lineno, alias.name))
        self.assertEqual(offenders, [])

    def test_generated_registry_is_current(self):
        subprocess.run(
            [sys.executable, "-B", str(PROJECT_ROOT / "scripts/project_index.py"), "--check"],
            cwd=PROJECT_ROOT,
            env=dict(os.environ),
            check=True,
        )
        import json

        config = json.loads((PROJECT_ROOT / "config/REGISTRY.json").read_bytes())
        by_name = {item["file"]: item for item in config["entries"]}
        self.assertNotIn("local.toml", by_name)
        for name in (
            "annual_recovery_release_v1.json",
            "early_financial_release_v2.json",
            "profit_pilot_release_v1.json",
            "style_cap_release_v2.json",
        ):
            self.assertEqual(by_name[name]["mutability"], "frozen")
            self.assertEqual(by_name[name]["role"], "pinned_runtime_input")

    def test_formula_preview_and_publish_must_use_formula_service(self):
        offenders: list[str] = []
        for sub in ("ui", "scripts"):
            for path in sorted((PROJECT_ROOT / sub).rglob("*.py")):
                tree = ast.parse(path.read_text(encoding="utf-8"))
                for node in ast.walk(tree):
                    if (
                        isinstance(node, ast.ImportFrom)
                        and node.module
                        and node.module.endswith("market_formula_store")
                    ):
                        names = {alias.name for alias in node.names}
                        if names & {"preview_formula", "publish_formula"}:
                            offenders.append(f"{sub}/{path.name}")
        self.assertEqual(
            offenders,
            [],
            f"禁止绕过 quant_core.formula_service 直接调用 preview_formula/publish_formula: {offenders}",
        )


if __name__ == "__main__":
    unittest.main()
