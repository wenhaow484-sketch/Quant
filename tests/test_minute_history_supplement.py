"""Isolated tests for the separate supplement, including missing trades and receipt identity."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from quant_core import minute_history_supplement as job
from quant_core.infra.database import memory_database
from quant_core.infra.hashing import fingerprint
from test_minute_matched import case

VERSION = "c" * 64
ANCHOR = dict(matched=1, disputed=0, close=0, conflicts=1)


def rejected():
    item, row, refs, _ = case()
    item.update(stock_code="000002.SZ", security_id="id2")
    row.update(
        stock_code="000002.SZ",
        security_id="id2",
        matched_same_labels=False,
        status="disputed",
        amount_basis="different",
    )
    return item, row, refs, None


class Supplement(TestCase):
    def test_leading_and_inactive_quotes_and_rejected_rows(self):
        with memory_database() as db:
            summary = job._stage(db, [case(), rejected()], VERSION, ANCHOR | dict(disputed=1, conflicts=2), 6)
            self.assertEqual(
                [summary[k] for k in ("total", "active", "leading", "later_empty")], [240, 238, 1, 1]
            )
            self.assertEqual(db.execute("select count(*),countif(matched) from coverage").fetchone(), (2, 1))
            self.assertEqual(
                db.execute("select count(*) from differences where decision='disputed'").fetchone(), (3,)
            )
            rows = db.execute("""select display_high,high,traded_high,amount_gap_fen,has_trade,
                                      executable,research_ready,replaces_minutes
                               from plain order by bar_time""").fetchall()
            self.assertEqual(rows[0], (11, None, None, None, False, False, False, False))
            self.assertEqual(rows[1], (10, 10, 10, 0, True, False, False, False))
            self.assertEqual(rows[6], (10, 10, None, None, False, False, False, False))
            self.assertEqual(
                db.execute("select count(*) from plain where stock_code='000002.SZ'").fetchone(), (0,)
            )

    def test_signed_deviations_and_threshold_no_netting(self):
        item, row, refs, frame = case()
        frame.loc[[1, 2, 3, 4], "amount"] = [997, 1003, 1001, 999]
        with memory_database() as db:
            stats = job._stage(db, [(item, row, refs, frame)], VERSION, ANCHOR, 3)
            self.assertEqual(
                [stats[k] for k in ("over_yuan", "outside", "one_fen", "sessions_over_yuan")], [2, 4, 4, 1]
            )
            self.assertEqual(
                db.execute("""select amount_gap_fen from plain
                              where amount_gap_fen<>0 order by bar_time""").fetchall(),
                [(-300,), (300,), (100,), (-100,)],
            )

    def test_unregistered_duplicate_and_wrong_denominator_blocked(self):
        for rows, anchor, count in (
            ([case(), case()], ANCHOR | dict(matched=2, conflicts=2), 6),
            ([case(), rejected()], ANCHOR, 6),
            ([case()], ANCHOR, 4),
        ):
            with memory_database() as db, self.assertRaisesRegex(ValueError, "decisions"):
                job._stage(db, rows, VERSION, anchor, count)
        item, row, refs, frame = case()
        frame["volume"] = frame.volume.astype(float)
        frame.loc[[1, 2], "volume"] = [100.5, 99.5]
        with memory_database() as db, self.assertRaisesRegex(ValueError, "units"):
            job._stage(db, [(item, row, refs, frame)], VERSION, ANCHOR, 3)

    def test_new_files_only_and_manifest_pin(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            s = SimpleNamespace(warehouse=root, reports=root / "reports")
            for opts in (
                dict(write=1),
                dict(write=True),
                dict(write=True, version="z"),
                dict(version=VERSION),
                dict(write=True, version=VERSION, manifest=VERSION),
                dict(manifest="../path"),
            ):
                with self.assertRaises(ValueError):
                    job.run(s, **opts)
            self.assertFalse(s.reports.exists())
            inputs = job._inputs()
            version = fingerprint(inputs)
            where = s.reports / job.FOLDER / version
            with memory_database() as db:
                summary = job._stage(db, [case()], version, ANCHOR, 3)
                doc = dict(
                    inputs=inputs,
                    version=version,
                    summary=summary,
                    finished_comparison_at="2025-01-01T00:00:00+00:00",
                    **job.FLAGS,
                )
                ref = job.base._publish(s, db, where, doc, lambda: None, True, None)["manifest"]
                self.assertEqual(
                    job.base._publish(s, db, where, doc, lambda: None, False, ref["sha256"])["status"],
                    "verified",
                )
                self.assertEqual(len(list(where.glob("*.parquet"))), 3)
                self.assertFalse(list(root.rglob("current*")))
                with patch.object(job, "_sources", side_effect=AssertionError("no live replay")):
                    self.assertEqual(job.status(s, ref["sha256"])["summary"], summary)
                    with self.assertRaises(ValueError):
                        job.status(s, "f" * 64)
                with self.assertRaises(ValueError):
                    job.base._publish(
                        s, db, where, doc | dict(replaces_minutes=True), lambda: None, False, ref["sha256"]
                    )
