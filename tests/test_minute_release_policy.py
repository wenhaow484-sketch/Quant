"""Offline checks for process upgrades, manual reviews and accepted minute coverage."""

from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pandas as pd

from quant_core.infra.artifacts import file_reference
from quant_core.infra.parquet import parquet_new
from quant_core.infra.publication import PublicationReader
from quant_core import minute_job
from quant_core.minute_job import resume_days
from quant_core.minute_quality import CONTRACT, QUALITY_SHA
from quant_core.minute_release_policy import compatible_quality, replacement_issue, valid_checkpoint

ORIGINAL = "c06e8f6a53c42cf84f214cc2187b9f627a656cc4e8089a059bbe185a28d173b2"


class MinutePublicationTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.settings = SimpleNamespace(warehouse=self.folder)
        self.date = "2026-09-01"
        self.pins = {"sha256": "0" * 64}
        self.plan = {"days": {self.date: "a", "2026-08-31": "a"}, "sources": {"a": "roster"}}
        self.ref = {"sha256": "1" * 64}
        self.index = {self.date: dict(ref=self.ref, version="one", day=self.date)}
        self.checkpoint = dict(publication=self.ref, plan=self.pins, quality_sha256=ORIGINAL)
        (self.folder / "days").mkdir()
        self.record = dict(
            trade_date=self.date,
            version="one",
            inputs=dict(contract=CONTRACT, source="roster", quality_sha256=ORIGINAL),
            statistics={key: dict(rows=240, securities=1) for key in ["plain", "post"]},
        )

    def pending(self, **kwargs):
        path = self.folder / "days" / (self.date + ".json")
        path.write_text(json.dumps(self.checkpoint), encoding="utf-8")
        reader = Mock()
        reader.json.return_value = self.record
        return resume_days(reader, self.folder, self.pins, self.plan, self.index, **kwargs)

    def test_verified_import_move_preserves_old_digest_and_review(self):
        self.record["inputs"]["opening_review"] = {"codes": ["000001.SZ"]}
        self.assertTrue(valid_checkpoint(self.checkpoint, self.record))
        self.assertEqual(self.pending(), ({self.date}, ["2026-08-31"], None))
        self.assertEqual(self.checkpoint["quality_sha256"], ORIGINAL)
        self.assertFalse(compatible_quality(self.record, active="9" * 64))
        self.assertFalse(valid_checkpoint(self.checkpoint | {"quality_sha256": "f" * 64}, self.record))
        self.record["inputs"]["contract"] = "another-contract"
        self.assertFalse(compatible_quality(self.record, active=ORIGINAL))

    def test_unknown_upgrade_or_source_stops_before_fetch(self):
        self.record["inputs"]["quality_sha256"] = self.checkpoint["quality_sha256"] = "2" * 64
        self.assertEqual(self.pending()[1:], ([], (self.date, "minute_checkpoint_quality_mismatch")))
        self.record["inputs"].update(quality_sha256=QUALITY_SHA, source="different")
        self.assertEqual(self.pending()[2], (self.date, "minute_checkpoint_source_mismatch"))

    def test_orphaned_or_stale_checkpoints_do_not_resume_as_new_days(self):
        self.checkpoint.update(publication={"sha256": "4" * 64})
        self.assertEqual(self.pending()[2][1], "minute_checkpoint_publication_mismatch")
        self.index[self.date]["version"] = "unexpected"
        self.assertEqual(self.pending()[2][1], "minute_catalog_version_mismatch")
        self.index.clear()
        self.assertEqual(self.pending()[2][1], "minute_checkpoint_missing_index")

    def test_preflight_uses_existing_automatic_repair_plan_and_never_allocates_transport(self):
        with (
            patch.object(minute_job, "job_folder", return_value=self.folder),
            patch.object(minute_job, "Backfill") as backfill,
            patch.object(minute_job, "_read_plan", return_value=(self.pins, self.plan)),
            patch.object(minute_job, "partitions", return_value=list(self.index.values())),
            patch.object(minute_job, "PublicationReader") as reader,
        ):
            self.assertEqual(minute_job.preflight(self.settings)["category"], "minute_frozen_plan_missing")
            self.assertEqual(list(self.folder.iterdir()), [self.folder / "days"])
            (self.folder / "plan.json").write_text("{}")
            reader.return_value.json.return_value = self.record
            self.pending()
            report = minute_job.preflight(self.settings)
            self.assertEqual((report["skipped"], report["pending"], report["next_day"]), (1, 1, "2026-08-31"))
            with patch.object(minute_job, "_repair_scope", return_value=(dict(sha256="4" * 64), {self.date})):
                report = minute_job.preflight(self.settings)
                self.assertEqual((report["retrying_indexed"], report["next_day"]), (1, self.date))
            (self.folder / "days" / (self.date + ".json")).unlink()
            self.record["inputs"]["source"] = "mismatched"
            report = minute_job.preflight(self.settings)
            self.assertEqual(report["category"], "minute_checkpoint_source_mismatch")
            backfill.assert_not_called()
            self.assertFalse((self.folder / "run.json").exists())

    def test_automatic_repair_cannot_unpublish_a_manual_review(self):
        self.record["inputs"]["opening_review"] = {"codes": ["000001.SZ"]}
        self.assertEqual(
            self.pending(repair_ref={"sha256": "3" * 64}, repair_days={self.date})[2],
            (self.date, "minute_opening_review_requires_revalidation"),
        )
        issue = replacement_issue(None, self.record, self.record | dict(version="another"))
        self.assertEqual(issue, "minute_opening_review_requires_revalidation")

    def coverage(self, key, symbol, valid=True):
        path = self.folder / (key + ".parquet")
        row = dict(
            trade_date=self.date,
            stock_code=symbol,
            security_id=symbol,
            status="accepted",
            adjustment="plain",
            shares_verified=valid,
            cny_verified=valid,
        )
        parquet_new(pd.DataFrame([row]), path)
        return {"coverage": file_reference(self.settings, path)}

    def test_empty_native_data_or_a_swapped_security_cannot_replace_accepted_rows(self):
        reader = PublicationReader(self.settings)
        previous = self.record | dict(files=self.coverage("before", "000001.SZ"))
        candidate = deepcopy(previous)
        candidate.update(version="new")
        candidate["statistics"]["post"].update(rows=0, securities=0)
        self.assertEqual(replacement_issue(reader, previous, candidate), "minute_accepted_coverage_regressed")
        candidate["statistics"] = previous["statistics"]
        for files in (self.coverage("other", "000002.SZ"), self.coverage("units", "000001.SZ", False)):
            candidate["files"] = files
            self.assertEqual(
                replacement_issue(reader, previous, candidate), "minute_accepted_coverage_regressed"
            )
        candidate["files"] = self.coverage("same", "000001.SZ")
        self.assertIsNone(replacement_issue(reader, previous, candidate))
