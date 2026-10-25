"""隔离临时目录内验证真实 Parquet/catalog；不调用 API 或读取本机数据库。"""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import duckdb
import pandas as pd

from quant_core.config import PROJECT_ROOT, load_settings, within_root
from quant_core.lake import Lake, parquet_new, query, request_key, sha256, verify_raw_payload
from quant_core.codec import encode_frame
from quant_core.normalize import SCHEMAS, build_universe, normalize
from quant_core.quality import validate_core


PARAMS = {"symbol": ["000001.SZ", "600000.SH"], "start_date": "2023-01-03", "end_date": "2023-01-03"}
PROVIDER = {"sdk_version": "synthetic", "credentials_persisted": False}


class LakeTests(unittest.TestCase):
    def setUp(self):
        scratch = PROJECT_ROOT / ".tmp" / "tests_v2"
        scratch.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="lake-", dir=scratch)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        # 不继承真实数据根目录或其他聊天的进程级覆盖项。
        isolated = {k: v for k, v in os.environ.items()
                    if k not in {"QUANT_CONFIG", "QUANT_DATA_ROOT", "PANDA_DATA_BASE_URL"}}
        self.environment = patch.dict(os.environ, isolated, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.config = self.root / "settings.toml"
        self.config.write_text("[paths]\ndata_root = " + json.dumps(self.root.as_posix()) + "\n", encoding="utf-8")
        self.settings = load_settings(self.config)

    def tables(self, close=10.5, batch="synthetic-batch"):
        metadata = {"batch_id": batch, "fetched_at": "2026-10-25T01:02:03Z", "params": PARAMS}
        daily = pd.DataFrame([
            dict(symbol=code, date="20230103", open=10, high=11, low=9, close=close,
                 volume=100, amount=1000, trade_status=0)
            for code in PARAMS["symbol"]
        ])
        name, prices = normalize("get_stock_daily", daily, metadata)
        tables = {name: prices, "universe": build_universe(prices)}
        name, table = normalize("get_stock_detail", pd.DataFrame([
            dict(symbol="000001.SZ", name="合成证券", listed_date="19910403", de_listed_date=None, status=0)
        ]), metadata | {"params": {"date": "2023-01-03"}})
        tables[name] = table
        name, table = normalize("get_stock_status_change", pd.DataFrame([
            dict(symbol="000001.SZ", date="20230101", change_date="20230103", type="合成未知动作",
                 name="合成证券", description="仅供离线测试")
        ]), metadata)
        tables[name] = table
        name, table = normalize("get_trade_cal", pd.DataFrame([
            dict(nature_date="20230103", is_trade=1)
        ]), metadata | {"params": {"exchange": "SH"}})
        tables[name] = table
        return tables

    def publish(self, lake, fingerprint="synthetic-v1", tables=None):
        tables = self.tables() if tables is None else tables
        quality = validate_core(tables)
        self.assertTrue(quality["structural_pass"], quality["structural_findings"])
        return lake.publish(tables, quality, fingerprint)

    def test_config_and_manifest_paths_cannot_escape_warehouse(self):
        self.assertEqual(self.settings.data_root, self.root.resolve())
        self.assertEqual(self.settings.catalog, self.root / "warehouse_v1" / "catalog.duckdb")
        for relative in ("../legacy", "nested/../../outside", str(self.root / "absolute")):
            with self.subTest(relative=relative), self.assertRaises(ValueError):
                within_root(self.root, relative)
        with Lake(self.settings) as lake:
            for relative in ("../outside", "raw/../../outside", str(self.root / "absolute")):
                with self.subTest(relative=relative), self.assertRaises(ValueError):
                    lake.path(relative)
            self.assertEqual(lake.path("raw/inside.parquet"), self.settings.raw / "inside.parquet")

    def test_raw_native_columns_payload_and_named_index_round_trip(self):
        original = pd.DataFrame({"symbol": ["000001.SZ", "600000.SH"], "amount": [1.25, 2.5]},
                                index=pd.Index(["second", "first"], name="source_row"))
        with Lake(self.settings) as lake:
            record = lake.save_raw("get_stock_daily", PARAMS, original, PROVIDER)
            restored, meta = lake.read_raw(record)
            pd.testing.assert_frame_equal(original, restored)
            self.assertEqual(meta["frame"]["columns"], list(original.columns))
            self.assertFalse(meta["empty_response"])
            with duckdb.connect() as con:
                stored = con.execute("SELECT * FROM read_parquet(?, hive_partitioning=false)",
                                     [str(lake.path(meta["parquet_path"]))]).fetchdf()
            self.assertTrue(set(original.columns).issubset(stored.columns))
            self.assertTrue({"__raw_index", "__raw_ordinal", "__raw_payload"}.issubset(stored.columns))
            self.assertEqual(stored["__raw_ordinal"].tolist(), [0, 1])
            self.assertEqual(lake.cached("get_stock_daily", dict(reversed(list(PARAMS.items()))))["batch_id"],
                             record["batch_id"])

    def test_mixed_objects_and_multiindex_use_lossless_payload(self):
        original = pd.DataFrame({"mixed": [{"k": 1}, [2, "three"], (4, None), b"five"]},
                                index=pd.MultiIndex.from_tuples([("A", 1), ("A", 2), ("B", 1), ("B", 2)],
                                                                names=["group", "row"]))
        with Lake(self.settings) as lake:
            record = lake.save_raw("get_stock_daily", PARAMS, original, PROVIDER)
            restored, meta = lake.read_raw(record)
            pd.testing.assert_frame_equal(original, restored)
            self.assertIn(meta["storage_layout"], {"native_columns_plus_lossless_payload", "lossless_json_envelope"})
            self.assertEqual(meta["frame"]["index_kind"], "MultiIndex")
            # DuckDB版本可以接受部分混合对象；另模拟原列不能编码，确保回退文件也能真实读回。
            def unsupported_native(frame, path):
                if "mixed" in frame:
                    raise duckdb.ConversionException("synthetic native encoding rejection")
                return parquet_new(frame, path)
            with patch("quant_core.lake.parquet_new", side_effect=unsupported_native):
                fallback = lake.save_raw("get_stock_daily", PARAMS, original, PROVIDER)
            restored_fallback, fallback_meta = lake.read_raw(fallback)
            self.assertEqual(fallback_meta["storage_layout"], "lossless_json_envelope")
            pd.testing.assert_frame_equal(original, restored_fallback)

    def test_empty_raw_response_keeps_columns_and_dtypes(self):
        original = pd.DataFrame({"symbol": pd.Series(dtype="string"), "value": pd.Series(dtype="Float64")})
        with Lake(self.settings) as lake:
            record = lake.save_raw("get_stock_daily", PARAMS, original, PROVIDER)
            restored, meta = lake.read_raw(record)
            self.assertTrue(meta["empty_response"])
            self.assertEqual(meta["frame"]["rows"], 0)
            pd.testing.assert_frame_equal(original, restored, check_index_type=False)

    def test_raw_readback_payload_row_count_and_order_are_verified(self):
        stored, metadata = encode_frame(pd.DataFrame({"value": [1, 2]}))
        verify_raw_payload(stored.iloc[::-1], metadata)
        with self.assertRaisesRegex(ValueError, "行数"):
            verify_raw_payload(stored.iloc[:1], metadata)
        duplicate = stored.copy()
        duplicate["__raw_ordinal"] = [0, 0]
        with self.assertRaisesRegex(ValueError, "行序"):
            verify_raw_payload(duplicate, metadata)
        altered = stored.copy()
        altered.loc[0, "__raw_payload"] = "[999]"
        with self.assertRaisesRegex(ValueError, "载荷哈希"):
            verify_raw_payload(altered, metadata)

    def test_raw_and_core_hash_tampering_is_rejected(self):
        with Lake(self.settings) as lake:
            record = lake.save_raw("get_stock_daily", PARAMS, pd.DataFrame({"value": [1]}), PROVIDER)
            meta = lake.load_meta(record)
            parquet_path = lake.path(meta["parquet_path"])
            with parquet_path.open("ab") as handle:
                handle.write(b"synthetic-tampering")
            with self.assertRaisesRegex(ValueError, "Parquet.*哈希"):
                lake.read_raw(record)
            another = lake.save_raw("get_stock_daily", PARAMS, pd.DataFrame({"value": [2]}), PROVIDER)
            with lake.path(another["manifest_path"]).open("a", encoding="utf-8") as handle:
                handle.write(" ")
            with self.assertRaisesRegex(ValueError, "manifest.*哈希"):
                lake.load_meta(another)
            manifest, _ = self.publish(lake)
            core_path = lake.path(manifest["files"][0]["path"])
        with core_path.open("ab") as handle:
            handle.write(b"synthetic-core-tampering")
        with self.assertRaisesRegex(ValueError, "Core.*哈希"):
            query(self.settings, "SELECT count(*) FROM candidate.daily_prices")

    def test_exclusive_parquet_and_writer_lock_reject_overwrite(self):
        path = self.root / "new.parquet"
        parquet_new(pd.DataFrame({"value": [1]}), path)
        original = sha256(path)
        with self.assertRaises(FileExistsError):
            parquet_new(pd.DataFrame({"value": [2]}), path)
        self.assertEqual(sha256(path), original)
        with Lake(self.settings) as lake:
            with lake.writer():
                with self.assertRaises(FileExistsError):
                    with lake.writer():
                        self.fail("不应获得第二个writer锁")
            self.assertFalse((self.settings.state / "writer.lock").exists())

    def test_sensitive_raw_values_redact_and_request_secrets_are_rejected(self):
        secret = "synthetic-never-a-real-credential"
        frame = pd.DataFrame({"token": [secret], "note": ["echo:" + secret],
                              "nested": [{"password": secret, "ordinary": "kept"}]})
        with self.assertRaises(ValueError):
            request_key("get_stock_daily", PARAMS | {"password": secret})
        with Lake(self.settings) as lake:
            record = lake.save_raw("get_stock_daily", PARAMS, frame, PROVIDER, secrets=(secret,))
            restored, meta = lake.read_raw(record)
            self.assertEqual(restored.token.iloc[0], "[REDACTED]")
            self.assertEqual(restored.note.iloc[0], "echo:[REDACTED]")
            self.assertEqual(restored.nested.iloc[0], {"password": "[REDACTED]", "ordinary": "kept"})
            self.assertNotIn(secret, json.dumps(meta, ensure_ascii=False))

    def test_candidate_research_views_and_month_partition_counts(self):
        tables = self.tables()
        with Lake(self.settings) as lake:
            manifest, created = self.publish(lake, tables=tables)
            self.assertTrue(created)
            daily_files = [row for row in manifest["files"] if row["table"] == "daily_prices"]
            self.assertEqual(len(daily_files), 1)  # 同月两只证券共同落在一个分区。
            self.assertIn("year=2023/month=01", daily_files[0]["path"])
            self.assertFalse(manifest["research_ready"])
        for name in SCHEMAS:
            with self.subTest(table=name):
                candidate = query(self.settings, f'SELECT count(*) AS n FROM candidate."{name}"')
                research = query(self.settings, f'SELECT count(*) AS n FROM research."{name}"')
                self.assertEqual(candidate.n.iloc[0], len(tables[name]))
                self.assertEqual(research.n.iloc[0], 0)

    def test_publication_fingerprint_reuses_existing_snapshot(self):
        with Lake(self.settings) as lake:
            first, created = self.publish(lake)
            before = {path.relative_to(self.settings.core) for path in self.settings.core.rglob("*") if path.is_file()}
            second, created_again = self.publish(lake)
            after = {path.relative_to(self.settings.core) for path in self.settings.core.rglob("*") if path.is_file()}
            self.assertTrue(created)
            self.assertFalse(created_again)
            self.assertEqual(first["snapshot_id"], second["snapshot_id"])
            self.assertEqual(before, after)
            self.assertEqual(lake.con.execute("SELECT count(*) FROM snapshots").fetchone()[0], 1)

    def test_refresh_adds_raw_and_snapshot_without_losing_old_query(self):
        with Lake(self.settings) as lake:
            first_record = lake.save_raw("get_stock_daily", PARAMS, pd.DataFrame({"value": [1]}), PROVIDER)
            old, _ = self.publish(lake, "before-refresh")
            second_record = lake.save_raw("get_stock_daily", PARAMS, pd.DataFrame({"value": [2]}), PROVIDER)
            refreshed, _ = self.publish(lake, "after-refresh", self.tables(close=10.75, batch="refreshed"))
            self.assertNotEqual(first_record["batch_id"], second_record["batch_id"])
            self.assertNotEqual(old["snapshot_id"], refreshed["snapshot_id"])
            self.assertEqual(lake.read_raw(first_record)[0].value.iloc[0], 1)
            self.assertEqual(lake.cached("get_stock_daily", PARAMS)["batch_id"], second_record["batch_id"])
            self.assertEqual(len(lake.latest_batches()), 1)
        sql = "SELECT close FROM candidate.daily_prices WHERE stock_code='000001.SZ'"
        self.assertEqual(query(self.settings, sql).close.iloc[0], 10.75)
        self.assertEqual(query(self.settings, sql, snapshot_id=old["snapshot_id"]).close.iloc[0], 10.5)

    def test_query_accepts_one_select_and_rejects_mutations(self):
        with Lake(self.settings) as lake:
            self.publish(lake)
        before = sha256(self.settings.catalog)
        for sql in ("CREATE TABLE unwanted(x INTEGER)", "DELETE FROM candidate.daily_prices",
                    "SELECT 1; SELECT 2", "DROP VIEW candidate.daily_prices"):
            with self.subTest(sql=sql), self.assertRaises(ValueError):
                query(self.settings, sql)
        self.assertEqual(query(self.settings, "WITH t AS (SELECT 1 AS x) SELECT x FROM t").x.iloc[0], 1)
        self.assertEqual(sha256(self.settings.catalog), before)

    def test_legacy_files_are_not_scanned_or_modified(self):
        legacy_path = self.root / "parquet" / "market" / "daily" / "legacy.parquet"
        parquet_new(pd.DataFrame({"stock_code": ["999999.SH"], "close": [999]}), legacy_path)
        legacy_database = self.root / "db" / "quant.duckdb"
        legacy_database.parent.mkdir()
        with duckdb.connect(str(legacy_database)) as con:
            con.execute("CREATE TABLE daily_price AS SELECT 999 AS marker")
        before = {path: (sha256(path), path.stat().st_mtime_ns) for path in (legacy_path, legacy_database)}
        with Lake(self.settings) as lake:
            self.publish(lake)
        result = query(self.settings, "SELECT stock_code FROM candidate.daily_prices ORDER BY stock_code")
        self.assertEqual(result.stock_code.tolist(), sorted(PARAMS["symbol"]))
        for path, evidence in before.items():
            self.assertEqual((sha256(path), path.stat().st_mtime_ns), evidence)


if __name__ == "__main__":
    unittest.main()
