"""合成旧库和 Git bundle 验证备份恢复，绝不读取本机历史数据。"""
import hashlib
import json
from pathlib import Path
import shutil
import os
import subprocess
import tempfile
import unittest

import duckdb

from quant_core.config import PROJECT_ROOT
from quant_core.maintenance import BackupVerificationError, verify_backup


class BackupTests(unittest.TestCase):
    def setUp(self):
        root = PROJECT_ROOT / ".tmp" / "tests_v2"
        root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="backup-", dir=root)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.original = self.root / "old_data"
        self.backup = self.root / "backup"
        (self.original / "db").mkdir(parents=True)
        (self.original / "parquet").mkdir()
        db = self.original / "db" / "quant.duckdb"
        parquet = self.original / "parquet" / "sample.parquet"
        with duckdb.connect(str(db)) as connection:
            connection.execute("CREATE TABLE daily_price(code VARCHAR)")
            connection.execute("COPY (SELECT * FROM range(7)) TO ? (FORMAT PARQUET)", [str(parquet)])
            connection.execute("CREATE VIEW prices_daily AS SELECT * FROM read_parquet('" + parquet.as_posix() + "')")
            tables = connection.execute("SELECT schema_name,table_name,sql FROM duckdb_tables() WHERE NOT internal").fetchall()
            views = connection.execute("SELECT schema_name,view_name,sql FROM duckdb_views() WHERE NOT internal").fetchall()
        shutil.copytree(self.original, self.backup / "data")
        (self.backup / "project").mkdir()
        (self.backup / "project" / "README.md").write_text("synthetic", encoding="utf-8")
        repo = self.root / "repo"
        repo.mkdir()
        def git(*args):
            subprocess.run(["git", *args], env=dict(os.environ), cwd=repo, check=True, capture_output=True)
        git("init", "--quiet")
        git("-c", "user.name=Synthetic test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "synthetic")
        git("bundle", "create", str(self.backup / "history.bundle"), "--all")
        def inventory(category):
            return {p.relative_to(self.backup / category).as_posix(): {
                "bytes": p.stat().st_size, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
                for p in (self.backup / category).rglob("*") if p.is_file()}
        self.manifest = {"data_root": str(self.original), "database": str(db),
                         "project": inventory("project"), "data": inventory("data"),
                         "tables": tables, "views": views,
                         "counts": {"main.daily_price": 0, "main.prices_daily": 7},
                         "parquet_checks": [{"path": "parquet/sample.parquet", "rows": 7}]}
        self.manifest_path = self.backup / "manifest.json"
        self.manifest_path.write_text(json.dumps(self.manifest), encoding="utf-8")

    def test_restore_uses_backup_and_preserves_source_and_bundle(self):
        original_hash = hashlib.sha256((self.original / "db/quant.duckdb").read_bytes()).hexdigest()
        # 原路径不再可用，恢复查询仍必须只靠备份成功。
        (self.original / "parquet/sample.parquet").rename(self.original / "parquet/unavailable.parquet")
        result = verify_backup(self.manifest_path, self.root / "scratch")
        self.assertEqual(result["restored_counts"], self.manifest["counts"])
        self.assertTrue(result["bundle_objects_restored"])
        self.assertEqual(result["verified"]["data"]["files"], 2)
        self.assertEqual(result["permanent_deletions"], 0)
        self.assertEqual(hashlib.sha256((self.original / "db/quant.duckdb").read_bytes()).hexdigest(), original_hash)

    def test_hash_tamper_fails_before_creating_restore(self):
        (self.backup / "project/README.md").write_text("tampered", encoding="utf-8")
        scratch = self.root / "scratch"
        with self.assertRaisesRegex(BackupVerificationError, "backup_file_hash_mismatch"):
            verify_backup(self.manifest_path, scratch)
        self.assertFalse(scratch.exists())

    def test_path_escape_and_protected_scratch_rejected(self):
        with self.assertRaisesRegex(BackupVerificationError, "scratch_overlaps_protected_root"):
            verify_backup(self.manifest_path, self.original / "scratch")
        self.manifest["project"]["../outside"] = {"bytes": 0, "sha256": "x"}
        self.manifest_path.write_text(json.dumps(self.manifest), encoding="utf-8")
        with self.assertRaisesRegex(BackupVerificationError, "manifest_path_escape"):
            verify_backup(self.manifest_path, self.root / "scratch")
