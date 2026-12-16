"""分钟查询完整性、预览分母和已选分区版本的回归。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import pandas as pd

from quant_core.data_api import iter_minute_batches, read_minute
from quant_core.lake import json_new, parquet_new
from quant_core.market_month import file_reference
from quant_core.minute_catalog import index_day


class MinuteReaderTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        root = Path(work.name)
        self.settings = SimpleNamespace(warehouse=root, data_root=root, state=root)
        self.first, self.last = "2026-11-26", "2026-11-27"
        self.window = dict(day_from=self.first, day_to=self.last)
        self.a = self.publish(self.first, "old", 69)
        self.b = self.publish(self.last, "second", 2)

    def publish(self, day, version, stocks, expected_ref=None):
        path = self.settings.warehouse / (version + ".parquet")
        times = [*pd.date_range(day + " 09:31", periods=120, freq="min"),
                 *pd.date_range(day + " 13:01", periods=120, freq="min")]
        codes = [f"{i:06d}.SZ" for i in range(1, stocks + 1)]
        rows = pd.MultiIndex.from_product([codes, times], names=["stock_code", "bar_time"]).to_frame(index=False)
        rows = rows.assign(security_id=rows.stock_code, trade_date=day, adjustment="plain", version=version)
        parquet_new(rows, path)
        file = file_reference(self.settings, path)
        manifest = dict(trade_date=day, version=version, statistics={"plain": {"rows": len(rows)}},
                        files={name: file for name in ("plain", "post", "coverage")})
        metadata = path.with_suffix(".json")
        json_new(metadata, manifest)
        ref = file_reference(self.settings, metadata)
        index_day(self.settings, ref, manifest, expected_ref=expected_ref)
        return ref

    def test_full_preview_and_symbol_use_one_denominator_across_days(self):
        full = read_minute(self.settings, **self.window)
        self.assertEqual(len(full), 17_040)
        self.assertEqual(full.attrs["total_rows"], len(full))
        self.assertFalse(full.attrs["truncated"])
        with self.assertWarnsRegex(UserWarning, "16,561 / 17,040"):
            preview = read_minute(self.settings, **self.window, limit=16_561)
        pd.testing.assert_frame_equal(preview, full.iloc[:16_561].reset_index(drop=True))
        by_code = read_minute(self.settings, **self.window, symbol=" 000002.sz ")
        self.assertEqual(len(by_code), 480)
        with self.assertWarnsRegex(UserWarning, "1 / 480"):
            one = read_minute(self.settings, **self.window, symbol="000002.SZ", limit=1)
        self.assertEqual(one.attrs["returned_rows"], 1)
        self.assertTrue(one.attrs["truncated"])
        self.assertEqual(one.iloc[0]["stock_code"], "000002.SZ")

    def test_stream_keeps_chronology_and_original_versions_during_republication(self):
        stream = iter_minute_batches(self.settings, **self.window)
        self.publish(self.first, "replacement", 1, expected_ref=self.a)
        blocks = list(stream)
        self.assertEqual([len(f) for f in blocks], [16_384, 176, 480])
        self.assertEqual([f.attrs["release_sha256"] for f in blocks],
                         [self.a["sha256"], self.a["sha256"], self.b["sha256"]])
        self.assertEqual([f.attrs["trade_date"] for f in blocks], [self.first, self.first, self.last])
        self.assertEqual(len(read_minute(self.settings, **self.window)), 720)

    def test_snapshot_survives_new_publication_and_checks_counts_beyond_preview(self):
        from quant_core import data_api
        from quant_core.infra.hashing import fingerprint
        from quant_core.schemas import SCHEMAS

        frozen=data_api.freeze_snapshot(self.settings,domains="minute_bars")
        self.assertEqual(data_api.verify_snapshot(frozen,self.settings)["files"],4)
        self.publish(self.first,"replacement",1,expected_ref=self.a)
        old=read_minute(self.settings,**self.window,snapshot=frozen)
        self.assertEqual(len(old),17_040)
        self.assertEqual(len(read_minute(self.settings,**self.window)),720)
        missing=read_minute(self.settings,**self.window,symbol="600030.SH")
        self.assertEqual(list(missing),list(SCHEMAS["minute_bars"].column_map))
        with self.assertRaises(KeyError):
            data_api.read_auction(self.settings,**self.window,snapshot=frozen)
        frozen['datasets']['minute_bars']['base'][self.last]['version']="another"
        frozen['sha256']=fingerprint(frozen['datasets'])
        with self.assertRaisesRegex(ValueError,"版本"):
            read_minute(self.settings,**self.window,snapshot=frozen,limit=1)

    def test_writer_cannot_overwrite_an_unexpected_new_or_replaced_day(self):
        for version, expected in [("late", None), ("stale", self.b)]:
            with self.assertRaisesRegex(ValueError, "minute_source_revised_during_review"):
                self.publish(self.first, version, 1, expected_ref=expected)
            self.assertEqual(len(read_minute(self.settings, **self.window)), 17_040)

    def test_exact_missing_and_invalid_queries(self):
        day = dict(day_from=self.last, day_to=self.last)
        exact = read_minute(self.settings, **day, limit=480)
        self.assertFalse(exact.attrs["truncated"])
        self.assertEqual(exact.attrs["release_sha256_by_day"], {self.last: self.b["sha256"]})
        missing = read_minute(self.settings, **day, symbol="000003.SZ", limit=3)
        self.assertEqual(missing.attrs["total_rows"], 0)
        self.assertFalse(missing.attrs["truncated"])
        self.assertEqual(list(iter_minute_batches(self.settings, **day, adjustment="post_derived")), [])
        for kwargs in (dict(day_from=self.last, day_to=self.first), day | {"limit": 0}, day | {"adjustment": "other"}):
            with self.assertRaises(ValueError):
                read_minute(self.settings, **kwargs)
