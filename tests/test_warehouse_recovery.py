"""Recovery tests must leave the source catalogs byte-identical."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from quant_core import catalog_registry, lhb_catalog
from quant_core.config import load_settings
from quant_core.infra.artifacts import file_reference
from quant_core.infra.database import catalog_connection
from quant_core.infra.hashing import sha256
from quant_core.infra.locking import exclusive_catalog_lock, LockHeldError
from quant_core.infra.publication import write_object
from quant_core.recovery import audit, drill


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        with patch.dict(os.environ, QUANT_DATA_ROOT=str(self.root / "source")):
            self.cfg = load_settings()
        self.cfg.core.mkdir(parents=True)
        self.cfg.state.mkdir(parents=True)

    def test_independent_catalog_writers_and_release_on_exception(self):
        path = self.cfg.catalog
        other = self.cfg.state / "other.duckdb"
        with self.assertRaisesRegex(RuntimeError, "stop"):
            with catalog_connection(path, read_only=False) as db:
                db.execute("create table items (i int)")
                with catalog_connection(other, read_only=False) as second:
                    second.execute("create table other_items (i int)")
                with self.assertRaises(LockHeldError):
                    with exclusive_catalog_lock(path, timeout=0):
                        self.fail()
                db.begin()
                db.execute("insert into items values (1)")
                raise RuntimeError("stop")
        with catalog_connection(path, read_only=False, timeout=0) as after:
            self.assertEqual(after.execute("from items").fetchall(), [])

    def test_read_only_inventory_does_not_execute_stale_views_or_ignore_errors(self):
        path = self.cfg.state / "market_old.duckdb"
        with catalog_connection(path, read_only=False) as db:
            db.execute("create table api_attempts as select 10 as id")
            db.execute("create view old_path as select 'Z:/core/old.parquet' as obsolete")
        invalid = self.cfg.state / "unknown.duckdb"
        invalid.write_bytes(b"unrecognized")
        before = sha256(path)
        result = audit.inventory(self.cfg)
        self.assertEqual(result["catalogs"], 2)
        self.assertEqual(result["groups"]["monthly_market"]["absolute_views"], 1)
        self.assertEqual(result["records"][0]["tables"]["api_attempts"], 1)
        self.assertEqual(result["records"][1]["retention"], "preserve_unverified")
        self.assertEqual(before, sha256(path))
        self.assertEqual(invalid.read_bytes(), b"unrecognized")

    def test_duplicate_audit_counts_hard_links_once_and_ignores_raw(self):
        a = self.cfg.core / "a.parquet"
        b = self.cfg.core / "b.parquet"
        a.write_bytes(b"fixture-x")
        b.write_bytes(a.read_bytes())
        (self.cfg.core / "same_length.parquet").write_bytes(b"fixture-y")
        self.cfg.raw.mkdir()
        (self.cfg.raw / "raw.parquet").write_bytes(a.read_bytes())
        alias = self.cfg.core / "hardlink.parquet"
        try:
            alias.hardlink_to(a)
        except PermissionError:
            # Some Windows sandboxes prohibit link creation. Repeat the inode as observed by the walker.
            with patch.object(
                audit, "_regular_files", return_value=[a, b, self.cfg.core / "same_length.parquet", a]
            ):
                result = audit.duplicate_inventory(self.cfg)
        else:
            result = audit.duplicate_inventory(self.cfg)
        self.assertEqual((result["files"], result["distinct_files"]), (4, 3))
        self.assertEqual(result["duplicate_groups"], 1)
        self.assertEqual(result["extra_logical_bytes"], len(a.read_bytes()))
        self.assertEqual(a.read_bytes(), b.read_bytes())

    def test_isolated_output_rejects_collisions_and_invalid_source_hash(self):
        for path in (self.cfg.data_root, self.cfg.core / "copy", self.root):
            with self.assertRaises(ValueError):
                drill.isolated(self.cfg, path)
        dest = drill.isolated(self.cfg, self.root / "new")
        with self.assertRaises(FileExistsError):
            drill.isolated(self.cfg, dest.data_root)
        file = self.cfg.core / "sample.json"
        file.write_text(json.dumps(dict(value=1)), encoding="utf-8")
        ref = file_reference(self.cfg, file)
        copy = drill._Copy(self.cfg, dest)
        self.assertEqual(copy.json(ref), dict(value=1))
        self.assertNotEqual(copy.file(ref), file)
        file.write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            copy.file(ref)
        self.assertEqual(json.loads((dest.core / file.name).read_bytes()), dict(value=1))
        with self.assertRaises(ValueError):
            catalog_registry._relative_warehouse_path(
                dest.warehouse, (self.root / "other.parquet").as_posix()
            )

    def test_catalog_rebuild_checks_duplicate_or_empty_month_selection(self):
        doc = dict(month="2026-11", version="1", counts={}, files={})
        ref = write_object(self.cfg, self.cfg.reports / "test", doc)
        with self.assertRaisesRegex(ValueError, "empty_restore"):
            lhb_catalog.register_many(self.cfg, [])
        with self.assertRaisesRegex(ValueError, "manifest_conflict"):
            lhb_catalog.register_many(self.cfg, [("2026-11", ref, doc | dict(version="2"))])
        self.assertFalse(lhb_catalog.db_path(self.cfg).exists())
