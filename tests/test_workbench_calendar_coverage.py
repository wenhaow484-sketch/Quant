import hashlib
import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import duckdb

from quant_core import workbench_calendar_coverage as coverage
from quant_core.config import Settings


def settings_for(root):
    wh = root / "warehouse"
    children = [wh / folder for folder in ("raw", "core", "mart", "state", "reports")]
    for child in children:
        child.mkdir(parents=True)
    return Settings(root / "settings.toml", root, wh, *children, wh / "catalog.duckdb", "")


def reference(path, root):
    return {"path": path.relative_to(root).as_posix(), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


class CalendarCoverageTests(unittest.TestCase):
    def test_dates_not_stocks_and_clock_boundary(self):
        cal = ["2026-12-01", "2026-12-02", "2026-12-03"]
        now = datetime(2026, 12, 2, 20, 29)
        for domain in coverage.DOMAINS:
            with self.subTest(domain=domain):
                before = coverage._month(domain, "2026-12", cal, set(), now)
                self.assertEqual((before["expected"], before["missing_dates"]), (1, cal[:1]))
                self.assertEqual((before["pending_dates"], before["future_dates"]), (cal[1:2], cal[2:]))
                early = coverage._month(domain, "2026-12", cal, set(cal[:2]), now)
                self.assertEqual((early["received"], early["pending_dates"]), (2, []))
                at_cutoff = coverage._month(domain, "2026-12", cal, set(), now.replace(minute=30))
                self.assertEqual((at_cutoff["expected"], at_cutoff["missing_dates"]), (2, cal[:2]))
                self.assertEqual((at_cutoff["pending_dates"], at_cutoff["future_dates"]), ([], cal[2:]))

    def test_missing_calendar_cannot_prove_gaps(self):
        m = coverage._month("daily", "2026-11", None, {"2026-11-02"}, datetime(2026, 12, 1))
        self.assertEqual((m["status"], m["expected"], m["missing_dates"]), ("unverified", None, []))
        m = coverage._month("opening_auction", "2012-01", ["2012-01-04"], set(), datetime(2026, 1, 1))
        self.assertEqual((m["status"], m["expected"], m["missing_dates"]), ("outside", None, []))

    def test_actual_historical_close_and_increment_union(self):
        with TemporaryDirectory() as tmp:
            s = settings_for(Path(tmp))
            core = s.core / "test"
            core.mkdir()
            first = core / "prices.parquet"
            increment = s.mart / "extra.parquet"
            with duckdb.connect() as db:
                db.execute("copy (select * from (values (date '2026-11-02', 1.0), "
                           "(date '2026-11-03',NULL)) t(trade_date,close)) to ? (format parquet)", [str(first)])
                db.execute("copy (select date '2026-11-02' trade_date, 2.0 as close) to ? (format parquet)",
                           [str(increment)])
            manifest = core / "manifest.json"
            manifest.write_text(json.dumps({"research_ready": False, "files": [
                {"table": "daily_prices", **reference(first, core)}]}), encoding="utf-8")
            base = {"root":core.relative_to(s.warehouse).as_posix(), "manifest":reference(manifest, s.warehouse)}
            history = {"months": {"2026-11": {"source": {"base_core": base}}}}
            received = {"days": {"2026-11-02":{"data":reference(increment, s.warehouse)}}}
            with patch.object(coverage.closing_update, "latest", return_value=received):
                self.assertEqual(coverage._daily_dates(s, 2026, history), {"2026-11-02"})
            first.write_bytes(b"modified")
            with self.assertRaises(ValueError), patch.object(coverage.closing_update, "latest", return_value=None):
                coverage._daily_dates(s, 2026, history)

    def test_calendar_denominator_and_catalog_refresh(self):
        with TemporaryDirectory() as tmp:
            s = settings_for(Path(tmp))
            observed = {"2026-11-02"}
            cal = ["2026-11-02","2026-11-03"]
            now = datetime(2026, 12, 2)
            with patch.object(coverage, "_year_calendar", return_value=cal), \
                 patch.object(coverage, "_daily_dates", side_effect=lambda *_: set(observed)) as lookup, \
                 patch.object(coverage, "_catalog_dates", return_value=set(cal)):
                first = coverage.calendar_coverage(s, 2026, now=now)
                self.assertEqual(first["months"]["daily"][10]["missing_dates"], ["2026-11-03"])
                coverage.calendar_coverage(s, 2026, now=now)
                self.assertEqual(lookup.call_count, 1)
                # An in-flight DuckDB WAL also changes the view's evidence generation.
                Path(str(coverage.minute_catalog.location(s)) + ".wal").write_bytes(b"new")
                observed.add(cal[1])
                second = coverage.calendar_coverage(s, 2026, now=now)
                self.assertEqual(second["months"]["daily"][10]["missing_dates"], ["2026-11-03"])
                self.assertEqual(lookup.call_count, 1)
                pointer = s.reports / "closing_update_v1" / "current.json"
                pointer.parent.mkdir(exist_ok=True)
                pointer.write_text("{}",encoding="utf-8")
                third = coverage.calendar_coverage(s, 2026, now=now)
                self.assertEqual(third["months"]["daily"][10]["status"], "complete")
                self.assertEqual(lookup.call_count, 2)
