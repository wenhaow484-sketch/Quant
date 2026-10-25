"""合成 API→Raw→Core→DuckDB 集成验证；不访问网络和旧数据目录。"""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core.config import load_settings
from quant_core.lake import query
from quant_core.pipeline import PipelineError, run_sample


PLAN = [
    {"method": "get_stock_daily", "params": {"symbol": code, "start_date": "20230103", "end_date": "20230103", "st": True},
     "expected_nonempty": True}
    for code in ("000001.SZ", "002411.SZ")
]


class FakeProvider:
    """上下文与 fetch 均记录调用，直接验证缓存不触发认证和下载。"""
    sensitive_values = ()

    def __init__(self, *, offset=0, fail_call=None, bad_ohlc=False, duplicate=False, conflict=False, empty=False):
        self.meta = {"source": "synthetic", "network_used": False}
        self.entered = 0
        self.calls = []
        self.offset = offset
        self.fail_call = fail_call
        self.bad_ohlc = bad_ohlc
        self.duplicate = duplicate
        self.conflict = conflict
        self.empty = empty

    def __enter__(self):
        self.entered += 1
        return self

    def __exit__(self, *_):
        return False

    def fetch(self, method, params):
        self.calls.append((method, params))
        if len(self.calls) == self.fail_call:
            raise RuntimeError("synthetic request failure")
        if self.empty:
            return pd.DataFrame()
        if method != "get_stock_daily":
            raise AssertionError("test plan only contains daily requests")
        row = dict(symbol=params["symbol"], date="20230103", open=10 + self.offset,
                   high=11 + self.offset, low=9 + self.offset, close=10.5 + self.offset,
                   volume=100, amount=1000, trade_status=0)
        if self.bad_ohlc:
            row["high"] = 1
        rows = [row]
        if self.duplicate:
            rows.append(dict(row))
        if self.conflict:
            rows.append(dict(row, close=10.2 + self.offset))
        return pd.DataFrame(rows)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        # Windows 沙箱的系统临时目录可能只允许建目录，测试文件放项目忽略目录。
        temporary_root = Path(__file__).resolve().parents[1] / ".tmp" / "tests"
        temporary_root.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="quant-pipeline-test-", dir=temporary_root)
        root = Path(self.temporary.name)
        self.environment = patch.dict(os.environ, {"QUANT_DATA_ROOT": str(root / "data")})
        self.environment.start()
        config = root / "settings.toml"
        config.write_text("[paths]\ndata_root = '" + (root / "data").as_posix() + "'\n", encoding="utf-8")
        self.settings = load_settings(config)

    def tearDown(self):
        self.environment.stop()
        self.temporary.cleanup()

    def test_repeat_uses_raw_cache_without_entering_provider(self):
        first_provider = FakeProvider()
        first = run_sample(self.settings, plan=PLAN, provider=first_provider)
        self.assertEqual(first["downloaded"], 2)
        self.assertEqual(first["reused"], 0)
        self.assertTrue(first["created_snapshot"])
        self.assertTrue(first["quality"]["structural_pass"])
        self.assertFalse(first["quality"]["research_ready"])
        self.assertEqual(first["row_counts"]["daily_prices"], 2)
        self.assertEqual(first_provider.entered, 1)
        second_provider = FakeProvider(fail_call=1)
        second = run_sample(self.settings, plan=PLAN, provider=second_provider)
        self.assertEqual(second["downloaded"], 0)
        self.assertEqual(second["reused"], 2)
        self.assertFalse(second["created_snapshot"])
        self.assertEqual(second["snapshot_id"], first["snapshot_id"])
        self.assertEqual(second_provider.entered, 0)
        self.assertEqual(second_provider.calls, [])
        count = query(self.settings, "SELECT count(*) AS n FROM candidate.daily_prices")
        self.assertEqual(count.n.iloc[0], 2)
        formal = query(self.settings, "SELECT count(*) AS n FROM research.daily_prices")
        self.assertEqual(formal.n.iloc[0], 0)

    def test_refresh_retains_queryable_previous_snapshot(self):
        first = run_sample(self.settings, plan=PLAN, provider=FakeProvider())
        second = run_sample(self.settings, plan=PLAN, provider=FakeProvider(offset=2), refresh=True)
        self.assertNotEqual(second["snapshot_id"], first["snapshot_id"])
        self.assertEqual(second["downloaded"], 2)
        old = query(self.settings, "SELECT close FROM candidate.daily_prices ORDER BY stock_code", snapshot_id=first["snapshot_id"])
        current = query(self.settings, "SELECT close FROM candidate.daily_prices ORDER BY stock_code")
        self.assertEqual(old.close.tolist(), [10.5, 10.5])
        self.assertEqual(current.close.tolist(), [12.5, 12.5])
        self.assertEqual(len(list(self.settings.raw.rglob("response.parquet"))), 4)

    def test_partial_failure_resume_only_retries_missing_request(self):
        failed = FakeProvider(fail_call=2)
        with self.assertRaises(PipelineError):
            run_sample(self.settings, plan=PLAN, provider=failed)
        self.assertEqual(len(list(self.settings.raw.rglob("response.parquet"))), 1)
        resumed = FakeProvider()
        result = run_sample(self.settings, plan=PLAN, provider=resumed)
        self.assertEqual(result["downloaded"], 1)
        self.assertEqual(result["reused"], 1)
        self.assertEqual(len(resumed.calls), 1)
        self.assertEqual(resumed.calls[0][1]["symbol"], "002411.SZ")
        self.assertEqual(result["row_counts"]["daily_prices"], 2)

    def test_invalid_refresh_does_not_replace_previous_snapshot(self):
        first = run_sample(self.settings, plan=PLAN, provider=FakeProvider())
        with self.assertRaises(PipelineError):
            run_sample(self.settings, plan=PLAN, provider=FakeProvider(bad_ohlc=True), refresh=True)
        current = query(self.settings, "SELECT close FROM candidate.daily_prices ORDER BY stock_code")
        old = query(self.settings, "SELECT close FROM candidate.daily_prices ORDER BY stock_code", snapshot_id=first["snapshot_id"])
        pd.testing.assert_frame_equal(current, old)
        self.assertEqual(current.close.tolist(), [10.5, 10.5])

    def test_exact_duplicate_rows_deduplicate(self):
        result = run_sample(self.settings, plan=PLAN, provider=FakeProvider(duplicate=True))
        self.assertEqual(result["row_counts"]["daily_prices"], 2)
        self.assertTrue(result["quality"]["structural_pass"])
        count = query(self.settings, "SELECT count(*) AS n FROM candidate.daily_prices")
        self.assertEqual(count.n.iloc[0], 2)

    def test_conflicting_rows_within_batch_fail(self):
        with self.assertRaises(PipelineError):
            run_sample(self.settings, plan=PLAN, provider=FakeProvider(conflict=True))
        self.assertTrue(list(self.settings.raw.rglob("response.parquet")))
        with self.assertRaises(ValueError):
            query(self.settings, "SELECT count(*) AS n FROM candidate.daily_prices")

    def test_expected_nonempty_response_cannot_publish_empty_success(self):
        with self.assertRaises(PipelineError):
            run_sample(self.settings, plan=PLAN, provider=FakeProvider(empty=True))


if __name__ == "__main__":
    unittest.main()
