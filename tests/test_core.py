import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import duckdb
import numpy as np
import pandas as pd

from quant_core.config import load_settings, within_root
from quant_core.dates import parse_dates
from quant_core.datasets import prepare_snapshots, split_snapshots
from quant_core.factors import FEATURES, build_features
from quant_core.market import normalize_qmt_daily
from quant_core.storage import connect_readonly, inspect_database, preview_daily, read_parquet, write_parquet_new


def sample():
    return pd.DataFrame({"stock_code": ["000001.SZ"], "trade_time": ["20250102"], "open": [10.0], "high": [11.0], "low": [9.0], "close": [10.5], "volume": [100], "amount": [105000.0]})


class ConfigTests(unittest.TestCase):
    def test_environment_override_does_not_create_directories(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"QUANT_DATA_ROOT": str(Path(tmp) / "absent")}):
            settings = load_settings()
            self.assertEqual(settings.database, Path(tmp) / "absent/db/quant.duckdb")
            self.assertFalse(settings.data_root.exists())

    def test_root_must_be_absolute(self):
        with patch.dict(os.environ, {"QUANT_DATA_ROOT": "relative"}):
            with self.assertRaises(ValueError):
                load_settings()

    def test_path_escape_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                within_root(Path(tmp), "../escape")
            with self.assertRaises(ValueError):
                within_root(Path(tmp), str(Path(tmp).resolve()))


class MarketTests(unittest.TestCase):
    def test_dates_formats_and_missing(self):
        result = parse_dates(pd.Series(["20250102", "20250102.0", "2025-01-02", "20250102000000", "2025-01-02 00:00:00", "", None]))
        self.assertTrue(result.iloc[:5].eq(pd.Timestamp("2025-01-02")).all())
        self.assertTrue(result.iloc[5:].isna().all())

    def test_invalid_date_is_not_guessed(self):
        for date in ["20250230", "1735776000000", "yesterday"]:
            with self.assertRaises(ValueError):
                parse_dates(pd.Series([date]))

    def test_normalization_preserves_units_and_raw_input(self):
        raw = sample()
        original = raw.copy(deep=True)
        result = normalize_qmt_daily(raw)
        pd.testing.assert_frame_equal(raw, original)
        self.assertEqual(result.volume.iloc[0], 100)
        self.assertEqual(result.volume_unit.iloc[0], "unknown")
        self.assertEqual(result.quality_status.iloc[0], "unverified")

    def test_duplicate_market_key_rejected(self):
        with self.assertRaises(ValueError):
            normalize_qmt_daily(pd.concat([sample(), sample()]))

    def test_null_nonfinite_and_bad_ohlc_rejected(self):
        for col, value in [("close", np.nan), ("close", np.inf), ("high", 2), ("volume", -1), ("stock_code", None)]:
            raw = sample()
            raw[col] = value
            with self.subTest(col=col, value=value), self.assertRaises(ValueError):
                normalize_qmt_daily(raw)


class StorageTests(unittest.TestCase):
    def test_missing_database_is_not_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "missing.duckdb"
            with self.assertRaises(FileNotFoundError):
                with connect_readonly(path):
                    pass
            self.assertFalse(path.exists())

    def test_readonly_database_rejects_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.duckdb"
            with duckdb.connect(str(path)) as con:
                con.execute("CREATE TABLE sample(id INTEGER)")
            before = path.read_bytes()
            with connect_readonly(path) as con:
                with self.assertRaises(duckdb.Error):
                    con.execute("INSERT INTO sample VALUES (1)")
            self.assertEqual(inspect_database(path)[0]["name"], "sample")
            self.assertEqual(before, path.read_bytes())

    def test_parquet_roundtrip_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "daily/sample.parquet"
            frame = normalize_qmt_daily(sample())
            write_parquet_new(frame, target)
            before = target.read_bytes()
            actual = read_parquet(target)
            self.assertEqual(actual.stock_code.tolist(), ["000001.SZ"])
            self.assertEqual(actual.volume.tolist(), [100])
            self.assertEqual(actual.quality_status.tolist(), ["unverified"])
            self.assertEqual(len(preview_daily(target.parent)), 1)
            with self.assertRaises(FileExistsError):
                write_parquet_new(frame, target)
            self.assertEqual(before, target.read_bytes())

    def test_publish_race_cannot_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "sample.parquet"
            operation = "rename" if os.name == "nt" else "link"
            original_publish = getattr(os, operation)

            def racing_publish(source, destination):
                Path(destination).write_bytes(b"another writer")
                return original_publish(source, destination)

            with patch("quant_core.storage.os." + operation, side_effect=racing_publish), self.assertRaises(FileExistsError):
                write_parquet_new(normalize_qmt_daily(sample()), target)
            self.assertEqual(target.read_bytes(), b"another writer")
            self.assertEqual(list(Path(tmp).glob(".quant-*")), [])


class FactorTests(unittest.TestCase):
    def setUp(self):
        self.window = pd.bdate_range("2024-01-01", periods=100)
        self.raw = pd.DataFrame({"date": self.window, "open": np.arange(100) + 10.0, "close": np.arange(100) + 10.0, "volume": 100.0, "money": 10000.0, "is_open": 1})

    def test_future_rows_cannot_change_past_factors(self):
        _, before, _ = build_features(self.raw, self.window)
        changed = self.raw.copy()
        changed.loc[80:, ["open", "close", "volume", "money"]] *= 10
        _, after, _ = build_features(changed, self.window)
        pd.testing.assert_frame_equal(before.iloc[:80], after.iloc[:80])
        self.assertAlmostEqual(before.ret5.iloc[70], 80 / 75 - 1)

    def test_halt_is_not_forward_filled(self):
        self.raw.loc[70, "is_open"] = 0
        _, factors, tradable = build_features(self.raw, self.window)
        self.assertFalse(tradable.iloc[70])
        self.assertTrue(pd.isna(factors.ret5.iloc[70]))
        self.assertTrue(pd.isna(factors.ma20_ratio.iloc[71]))

    def test_duplicate_daily_rows_rejected(self):
        with self.assertRaises(ValueError):
            build_features(pd.concat([self.raw, self.raw.iloc[:1]]), self.window)


class DatasetTests(unittest.TestCase):
    def snapshots(self):
        data = pd.DataFrame({"date": ["20241201", "20241225", "20250102", "20250103", "20251225", "20260102"], "code": ["000001.SZ"] * 6, "entry_date": ["20241202", "20241226", "20250103", "20250106", "20251226", ""], "exit_date": ["20241220", "20250120", "20250130", "", "20260120", ""], "future_return": [0.1, 0.2, 0.3, np.nan, 0.4, np.nan]})
        for feature in FEATURES:
            data[feature] = 1.0
        return data

    def test_split_purges_future_training_labels_without_dropping_candidates(self):
        data = prepare_snapshots(self.snapshots())
        train, valid, test = split_snapshots(data)
        self.assertEqual(len(train), 1)
        self.assertEqual(len(valid), 3)
        self.assertEqual(int(valid.evaluation_label_ok.sum()), 1)
        self.assertEqual(len(test), 1)
        self.assertFalse(valid.label_ok.all())

    def test_valid_label_requires_dates(self):
        raw = self.snapshots()
        raw.loc[0, "exit_date"] = ""
        with self.assertRaises(ValueError):
            prepare_snapshots(raw)

    def test_duplicate_snapshot_keys_rejected(self):
        raw = self.snapshots()
        with self.assertRaises(ValueError):
            prepare_snapshots(pd.concat([raw, raw.iloc[:1]]))


if __name__ == "__main__":
    unittest.main()
