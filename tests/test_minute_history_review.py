"""Synthetic plans, signed references and real DuckDB/Parquet reads, entirely in a temporary tree."""

from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_minute_conflicts as fixture
from quant_core import minute_amount_bounds as bounds, minute_catalog, minute_history_review as review
from quant_core import minute_history_checks as checks, minute_job, minute_source
from quant_core.infra.artifacts import file_reference, json_new
from quant_core.infra.database import memory_database
from quant_core.infra.hashing import fingerprint
from quant_core.infra.locking import LockHeldError, exclusive_file_lock
from quant_core.infra.parquet import parquet_new
from quant_core.infra.publication import PublicationReader, write_object


class HistoryTest(unittest.TestCase):
    last = "2020-06-10"
    first = "2020-06-09"

    def setUp(self):
        self.fx = fixture.ConflictTest()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.s = self.fx.s
        self.folder = minute_job.job_folder(self.s, minute_job.START, minute_job.END, 512)
        self.root = self.s.reports / review.FOLDER
        self.reader = PublicationReader(self.s)
        edge = "2020-06-11"
        anchor = write_object(self.s, self.s.reports / minute_source.KIND / "conflicts_v1" / "ranges",
                              dict(contract="minute-conflicts-v1", start=edge, through=edge, days=[dict(day=edge)],
                                   registered_days=1, reviewed_days=1, next_day=None))
        self.enterContext(patch.object(bounds, "RANGE", anchor["sha256"]))

    def prepare(self, *days, adjust=None, missing_post=False, failed=False):
        def change(mode, frame):
            frame.loc[:1, minute_source.PRICE] = frame.loc[3, "close"]
            if adjust:
                adjust(mode, frame)

        sources = {}
        mapping = {"2020-06-11": "anchor"}
        for day in days or (self.last,):
            obj = self.fx.make_day(day, change=change, missing_post=missing_post)
            source = obj["inputs"]["source"]
            key = fingerprint(source)
            mapping[day] = key
            sources[key] = source
        ref = write_object(self.s, self.folder / "plans",
                           {"from": minute_job.START, "through": minute_job.END, "batch_size": 512,
                            "methods": minute_job.METHODS, "days": mapping, "sources": sources})
        contract = (ref["sha256"], len(mapping), min(mapping), max(mapping))
        self.enterContext(patch.object(review, "PLAN", contract))
        json_new(self.folder / "plan.json", ref)
        for p in minute_catalog.partitions(self.s, self.first, self.last):
            entry = self.reader.json(p["ref"])
            json_new(self.folder / "days" / (p["day"] + ".json"),
                     dict(plan=ref, publication=p["ref"], quality_sha256=entry["inputs"]["quality_sha256"],
                          daily_comparison_failed=["000001.SZ"] if failed else []))
        return obj

    def publish(self, start=None):
        p = review.plan(self.s, start)
        return review.review(self.s, start=p["start"], write=True, plan_sha256=p["plan_sha256"])

    def test_read_only_plan_and_unpublished_status(self):
        self.prepare()
        self.assertIsNone(review.status(self.s))
        self.assertEqual(review.plan(self.s)["days"], 1)
        self.assertFalse(self.root.exists())
        with self.assertRaisesRegex(ValueError, "invalid_start"):
            review.plan(self.s, "2020-06-11")
        with self.assertRaisesRegex(ValueError, "review_mode"):
            review.review(self.s, write="false", start=self.last, plan_sha256="a"*64)
        with self.assertRaisesRegex(ValueError, "plan_changed"):
            review.review(self.s, write=True, start=self.last, plan_sha256="a"*64)
        with self.assertRaisesRegex(ValueError, "digest"):
            review.review(self.s, receipt_sha256="../invalid")
        self.assertIsNone(review.status(self.s))

    def test_empty_ledger_replay_and_idempotent_publish(self):
        self.prepare()
        parts = minute_catalog.partitions(self.s, self.first, self.last)
        r = self.publish()
        self.assertEqual(r["summary"]["plain"]["active"], 238)
        self.assertEqual(r["summary"]["plain"]["ledger_rows"], 0)
        self.assertFalse(any(r["summary"]["distances"].values()))
        self.assertFalse(r["research_ready"] or r["executable"] or r["replaces_minutes"])
        same = self.publish()
        self.assertEqual((same["status"], same["receipt"]), ("reused", r["receipt"]))
        old = review.review(self.s, receipt_sha256=r["receipt"]["sha256"])
        self.assertEqual((old["status"], old["summary"]), ("verified", r["summary"]))
        self.assertEqual(parts, minute_catalog.partitions(self.s, self.first, self.last))

    def test_single_sided_deviation_and_distance_threshold(self):
        def adjust(mode, frame):
            if mode == "plain":
                frame.loc[5, "amount"] += 10
                frame.loc[6, "amount"] -= 10
            else:
                frame.loc[6, "high"] += 2
        self.prepare(adjust=adjust)
        r = self.publish()["summary"]
        self.assertEqual(r["prices"]["price_conflicts"], 1)
        self.assertEqual(r["prices"]["adjustments"]["post"]["price_conflicts"], 1)
        self.assertEqual(r["prices"]["adjustments"]["plain"]["price_conflicts"], 0)
        self.assertEqual(r["plain"]["over_yuan"], 2)
        self.assertEqual(r["distances"]["one_percent"], 2)

    def test_partial_units_stop_without_filling(self):
        def adjust(mode, frame):
            if mode == "plain":
                frame.loc[10, "amount"] += 2
        self.prepare(adjust=adjust)
        with self.assertRaisesRegex(ValueError, "partial_units"):
            self.publish()
        self.assertIsNone(review.status(self.s))

    def test_request_failure_and_comparison_failure_do_not_disappear(self):
        self.prepare(missing_post=True)
        with self.assertRaisesRegex(ValueError, "request_scope"):
            self.publish()

    def test_incomplete_comparison_is_stopped(self):
        self.prepare(failed=True)
        with self.assertRaisesRegex(ValueError, "checkpoint"):
            self.publish()

    def test_full_replay_detects_wire_change_even_without_price_exceptions(self):
        obj = self.prepare()
        saved = self.publish()
        ref = obj["inputs"]["raw"]["post"][0]
        self.reader.file(self.reader.json(ref)["data"]).write_bytes(b"synthetic damage")
        with self.assertRaises(ValueError):
            review.review(self.s, receipt_sha256=saved["receipt"]["sha256"])
        self.assertEqual(review.status(self.s)["receipt"], saved["receipt"])

    def test_240_distinct_times_can_include_lunch(self):
        obj = deepcopy(self.prepare())
        roster = minute_source.day_reference(self.s, self.last, obj["inputs"]["source"])
        with memory_database() as db:
            old = self.reader.file(obj["files"]["post"])
            df = db.execute("select * from read_parquet(?) order by bar_time", [str(old)]).df()
            df.loc[119, "bar_time"] = df.loc[119, "bar_time"].replace(hour=12)
            altered = self.s.raw / "lunch.parquet"
            parquet_new(df, altered)
            obj["files"]["post"] = file_reference(self.s, altered)
            with self.assertRaisesRegex(ValueError, "clock_or_key_post"):
                checks._identity(db, self.reader, obj, roster)

    def test_plan_rejects_missing_middle_date_and_wrong_checkpoints(self):
        self.prepare(self.first, self.last)
        parts = minute_catalog.partitions(self.s, self.first, self.last)
        for subset in ([parts[-1]], [parts[0], *parts]):
            with patch.object(minute_catalog, "partitions", return_value=subset):
                with self.assertRaisesRegex(ValueError, "missing_or_unexpected_day"):
                    review.plan(self.s)
        selected = review.plan(self.s)
        saved = self.folder / "days" / (self.last + ".json")
        saved.write_bytes((self.folder / "days" / (self.first + ".json")).read_bytes())
        with self.assertRaisesRegex(ValueError, "plan_changed"):
            review.review(self.s, start=self.first, write=True, plan_sha256=selected["plan_sha256"])
        with self.assertRaisesRegex(ValueError, "checkpoint"):
            self.publish()

    def test_extending_does_not_replace_old_history_or_shrink_range(self):
        self.prepare(self.first, self.last)
        narrow = self.publish(self.last)
        self.assertEqual(narrow["registered_earlier"], 1)
        wider = self.publish()
        self.assertEqual(wider["days"], 2)
        self.assertEqual(self.reader.json(wider["receipt"])["previous"], narrow["receipt"])
        self.assertEqual(review.review(self.s, receipt_sha256=narrow["receipt"]["sha256"])["days"], 1)
        with self.assertRaisesRegex(ValueError, "prior_changed_or_lost"):
            self.publish(self.last)
        with patch.object(review, "_measure", side_effect=AssertionError):
            self.assertEqual(review.status(self.s)["receipt"], wider["receipt"])

    def test_lock_and_changed_catalog_leave_pointer_untouched(self):
        self.prepare()
        with exclusive_file_lock(self.root / "writer.lock", timeout=0):
            with self.assertRaises(LockHeldError):
                self.publish()
        ready = review.plan(self.s)
        scope = review._scope(self.s, self.last)
        changed = deepcopy(scope)
        changed[0]["members"][0]["catalog"] = "0"*64
        with patch.object(review, "_scope", side_effect=[scope, changed]):
            with self.assertRaisesRegex(ValueError, "changed_during_review"):
                review.review(self.s, write=True, start=self.last, plan_sha256=ready["plan_sha256"])
        self.assertIsNone(review.status(self.s))
        self.assertEqual(self.publish()["status"], "published")

    def test_changed_ledger_or_pointer_fails_replay(self):
        self.prepare()
        ref = self.publish()["receipt"]
        item = self.reader.json(ref)["inputs"]["days"][0]["amounts"]
        self.reader.file(self.reader.json(item["receipt"])["data"]).write_bytes(b"bad")
        with self.assertRaises(ValueError):
            review.review(self.s, receipt_sha256=ref["sha256"])
        (self.root / "current.json").write_text(json.dumps(ref | {"path": "reports/no.json"}))
        with self.assertRaisesRegex(ValueError, "invalid_ref"):
            review.status(self.s)

    def test_offsetting_native_amount_mutations_are_not_hidden_by_daily_totals(self):
        obj = deepcopy(self.prepare())
        roster = minute_source.day_reference(self.s, self.last, obj["inputs"]["source"])
        with memory_database() as db:
            old = self.reader.file(obj["files"]["plain"])
            df = db.execute("select * from read_parquet(?) order by bar_time", [str(old)]).df()
            for key in ("amount_native", "amount_cny"):
                df.loc[3, key] += 1
                df.loc[4, key] -= 1
            altered = self.s.raw / "compensating.parquet"
            parquet_new(df, altered)
            obj["files"]["plain"] = file_reference(self.s, altered)
            checks._identity(db, self.reader, obj, roster)
            with self.assertRaisesRegex(ValueError, "native_replay_plain"):
                checks._replay(db, self.reader, obj, roster)

    def test_replay_rejects_misclassified_coverage_and_wrong_path(self):
        obj = deepcopy(self.prepare())
        roster = minute_source.day_reference(self.s, self.last, obj["inputs"]["source"])
        with memory_database() as db:
            df = db.execute("select * from read_parquet(?)",
                            [str(self.reader.file(obj["files"]["coverage"]))]).df()
            df.loc[df.adjustment == "plain", "status"] = "suspended_zero_bars"
            altered = self.s.raw / "wrong_status.parquet"
            parquet_new(df, altered)
            obj["files"]["coverage"] = file_reference(self.s, altered)
            with self.assertRaisesRegex(ValueError, "acceptance_replay_plain"):
                checks._replay(db, self.reader, obj, roster)
        selected, frozen, parts, _ = review._scope(self.s, self.last)
        selected["members"][0]["files"]["post"] = "wrong/path.parquet"
        with self.assertRaisesRegex(ValueError, "catalog_files"):
            review._measure(self.s, self.root, selected, frozen, parts, True)

    def test_no_trading_day_inside_selection_can_be_skipped(self):
        self.prepare(self.first, self.last)
        context, plan, root = review._context(self.s)
        plan["days"]["2020-06-05"] = "no_partition"
        plan["days"]["2020-06-08"] = "no_partition"
        with patch.object(review, "_context", return_value=(context, plan, root)):
            with self.assertRaisesRegex(ValueError, "missing_or_unexpected_day"):
                review.plan(self.s, "2020-06-05")

    def test_plan_digest_and_shape_are_checked_before_any_release(self):
        self.prepare()
        for key in (0, 1, 2, 3):
            expected = list(review.PLAN)
            expected[key] = "different"
            with patch.object(review, "PLAN", tuple(expected)):
                with self.assertRaisesRegex(ValueError, "wrong_history_plan"):
                    review.plan(self.s)

    def test_rule_upgrade_requires_fresh_replay_and_keeps_previous_version(self):
        self.prepare()
        original = self.publish()
        with patch.object(review, "_implementation", return_value={"new.py": "4"*64}):
            with self.assertRaisesRegex(ValueError, "source_changed"):
                review.status(self.s)
            with self.assertRaisesRegex(ValueError, "plan_changed"):
                review.review(self.s, receipt_sha256=original["receipt"]["sha256"])
            with patch.object(checks, "_replay", wraps=checks._replay) as actual:
                replacement = self.publish()
                actual.assert_called_once()
            self.assertNotEqual(original["version"], replacement["version"])
            self.assertEqual(self.reader.json(replacement["receipt"])["previous"], original["receipt"])
            self.assertEqual(review.status(self.s)["summary"], original["summary"])
        self.assertEqual(review.review(self.s, receipt_sha256=original["receipt"]["sha256"])["status"],
                         "verified")

    def test_cli_blocks_missing_or_abbreviated_flags(self):
        script = Path(__file__).resolve().parents[1] / "scripts/minute_history_review.py"
        for flags in (["run"], ["verify", "--write"], ["plan", "--wri"], ["status", "--from", self.last]):
            result = subprocess.run([sys.executable, "-B", str(script), *flags], capture_output=True)
            self.assertEqual(result.returncode, 2, result.stderr)
