"""Synthetic minute money bounds. Never use the workstation's catalog."""

from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from quant_core import minute_amount_bounds as job
from quant_core.infra.artifacts import file_reference
from quant_core.infra.database import memory_database
from quant_core.infra.hashing import fingerprint, sha256
from quant_core.infra.parquet import quote
from quant_core.infra.publication import PublicationReader, write_object


class Bounds(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.s = SimpleNamespace(warehouse=self.root, reports=self.root / "reports")
        self.db = stack.enter_context(memory_database(threads=1))
        self.frozen = dict(day="2026-01-05", symbol="000001.SZ")
        self.src = self._save("base", fingerprint(self.frozen))
        daily = dict(version=self.src["version"], trade_date=self.frozen["day"], inputs=self.frozen,
                     statistics=dict(plain=dict(rows=240, securities=1, shares_verified=1, cny_verified=1)), files=dict(plain=self.src["file"]))
        frozen = write_object(self.s, self.s.reports / "days", daily)
        anchor = write_object(
            self.s, self.s.reports / job.KIND / "conflicts_v1" / "ranges",
            dict(contract="minute-conflicts-v1", next_day=None, registered_days=1, reviewed_days=1,
                 days=[dict(day=self.frozen["day"], source=frozen)]))
        stack.enter_context(patch.object(job, "RANGE", anchor["sha256"]))
        ip = dict(contract="minute-matched-ordinary-v1")
        extra = self._save("extra", fingerprint(ip))
        manifest = dict(inputs=ip, version=extra["version"], files=dict(plain=extra["file"]),
                        summary=dict(overlap=0, rows=240, decisions=dict(matched=1)), **job.FLAGS)
        ref = write_object(self.s, self.s.reports / "matched", manifest | dict(payload_sha256=fingerprint(manifest)))
        stack.enter_context(patch.object(job, "SUPPLEMENT", ref))

    def _save(self, tag, version, *, count=240, amount="1000.00", volume="100", clock="i", code="000001.SZ"):
        path = self.root / (tag + ".parquet")
        self.db.execute(f"""copy (select date '2026-01-05' as trade_date, '{code}' as stock_code, 'id' security_id,
           timestamp '2026-01-05 09:31' + ({clock}) * interval '1 minute' as bar_time, '1m' as frequency,
           'plain' as adjustment, '{version}' as version,
           (case when i=0 then null else 10.00 end)::double as low,
           (case when i=0 then null when i=8 then 11.00 else 10.00 end)::double as high,
           (case when i=0 then 0 else {volume} end)::double as volume_shares,
           (case i when 0 then 0 when 1 then 999.00 when 2 then 1001.00 when 3 then 1001.01
                   when 4 then 998.99 when 5 then 999.99 when 8 then 1100.00 else {amount} end)::double as amount_cny
            from range({count}) t(i)) to {quote(path)} (format parquet)""")
        return dict(name=tag, day="2026-01-05", version=version, file=file_reference(self.s, path), rows=240, unknown=0)

    def test_monitor_recomputes_distances_using_all_differences(self):
        from quant_core.collection_checks import _distance

        info = job._measure(self.db, self.root / "base.parquet", self.src)
        path = self.root / "ledger.parquet"
        self.db.execute(f"copy ({job.DIFFERENCES}) to {quote(path)} (format parquet)")
        row = _distance(self.db, path, self.src, info)
        self.assertEqual((row["one_fen"], row["tenth_percent"], row["one_percent"]), (4, 4, 0))
        for src, stats in ((self.src, info | dict(ledger_rows=1)), (self.src | dict(day="2026-01-06"), info),
                           (self.src | dict(version="old"), info)):
            with self.assertRaises(ValueError):
                _distance(self.db, path, src, stats)

    def test_monitor_small_trade_unknown_units_and_exact_threshold(self):
        from quant_core.collection_checks import _distance

        path = self.root / "small.parquet"
        query = """select date '2026-01-05' as trade_date, timestamp '2026-01-05 09:31' as bar_time,
                   'v' as version, * from (values
                   (1000, 1000, 1, 990, -10, 'below_low'),
                   (990, 1000, 100, 101000, 1000, 'above_high'),
                   (990, 1000, 1, 1009, 9, 'above_high'),
                   (null, null, null, null, null, 'units_unverified'))
                   t(low_fen, high_fen, shares, amount_fen, delta_fen, reason)"""
        self.db.execute(f"copy ({query}) to {quote(path)} (format parquet)")
        stats = dict(ledger_rows=4, unknown_units=1, over_yuan=1, active=3, invalid=0)
        src = dict(version="v", day=None)
        row = _distance(self.db, path, src, stats)
        self.assertEqual((row["one_percent"], row["one_percent_100_shares"], row["one_percent_small_amount"]),
                         (2, 1, 1))
        for i, bad in enumerate((query.replace("990, -10", "991, -10"),
                                 query.replace("below_low", "above_high"),
                                 query.replace("null, null, 'units", "0, null, 'units"))):
            path = self.root / f"invalid-{i}.parquet"
            self.db.execute(f"copy ({bad}) to {quote(path)} (format parquet)")
            with self.assertRaises(ValueError):
                _distance(self.db, path, src, stats)

    def test_distinguish_one_cent_one_yuan_and_larger(self):
        info = job._measure(self.db, self.root / "base.parquet", self.src)
        self.assertEqual([info[k] for k in ("total", "active", "differences", "over_yuan", "above", "below",
                                            "flat", "max_gap_fen", "sessions_over_yuan")],
                         [240, 239, 5, 2, 1, 1, 2, 101, 1])
        self.assertEqual([v[-2] for v in self.db.execute(job.DIFFERENCES).fetchall()], [-100, 100, 101, -101, -1])

    def test_partial_or_duplicate_or_bad_units_rejected(self):
        for i, args in enumerate((dict(count=239), dict(clock="i%10"), dict(amount="1000.001"),
                                   dict(volume="101.5"), dict(amount="null"))):
            src = self._save(str(i), "test", **args)
            with self.assertRaisesRegex(ValueError, "bounds_invalid"):
                job._measure(self.db, self.root / src["file"]["path"], src)

    def test_missing_units_must_be_declared_as_a_whole_security_day(self):
        original = self.root / "base.parquet"
        copy = self.root / "unknown.parquet"
        self.db.execute(f"""copy (select * replace(null::double as volume_shares, null::double as amount_cny)
                             from read_parquet(?)) to {quote(copy)} (format parquet)""", [str(original)])
        with self.assertRaisesRegex(ValueError, "bounds_invalid"):
            job._measure(self.db, copy, self.src)
        stats = job._measure(self.db, copy, self.src | dict(unknown=240))
        self.assertEqual([stats[k] for k in ("ledger_rows","unknown_units","active","differences")], [240,240,0,0])
        rows = self.db.execute(job.DIFFERENCES).fetchall()
        self.assertIsNone(stats["max_gap_fen"])
        self.assertEqual(len(rows), 240)
        self.assertTrue(all(r[-1] == 'units_unverified' and r[-2] is None and r[-3] is None for r in rows))

    def test_wrong_day_or_version(self):
        for delta in (dict(day="2025-01-05"), dict(version="another")):
            with self.assertRaisesRegex(ValueError, "bounds_invalid"):
                job._measure(self.db, self.root / "base.parquet", self.src | delta)

    def test_empty_difference_file(self):
        job._measure(self.db, self.root / "base.parquet", self.src)
        self.db.execute("update checks set delta=0")
        clean = job.immutable_parquet(self.db, job.DIFFERENCES, self.root / "clean.parquet")
        job._compare(self.db, clean)
        self.db.execute("update checks set delta=100 where shares>0")
        with self.assertRaisesRegex(ValueError, "bounds_readback_mismatch"):
            job._compare(self.db, clean)

    def test_plan_publish_verify_and_preserve_both_scopes(self):
        info = job.run(self.s)
        self.assertEqual(info["days"], 1)
        self.assertFalse((self.s.reports / job.FOLDER).exists())
        saved = job.run(self.s, write=True)
        self.assertFalse(saved["executable"] or saved["research_ready"] or saved["replaces_minutes"])
        self.assertEqual(saved["summary"]["plain"]["total"], 240)
        self.assertEqual(saved["summary"]["supplement"]["total"], 240)
        self.assertEqual(job.run(self.s, write=True)["manifest"], saved["manifest"])
        checked = job.run(self.s, manifest_sha256=saved["manifest"]["sha256"])
        self.assertEqual(checked["status"], "verified")
        self.assertEqual(checked["summary"], saved["summary"])
        with self.assertRaisesRegex(ValueError, "digest_mismatch"):
            job.run(self.s, manifest_sha256="f"*64)

    def test_tampered_output_not_regenerated(self):
        ref = job.run(self.s, write=True)["manifest"]
        reader = PublicationReader(self.s)
        check = reader.json(reader.json(ref)["parts"][0]["receipt"])
        path = reader.file(check["data"])
        path.write_bytes(b"synthetic")
        changed = sha256(path)
        with self.assertRaises(ValueError):
            job.run(self.s, write=True)
        self.assertEqual(sha256(path), changed)

    def test_explicit_write_and_valid_hash_only(self):
        for args in (dict(write=1), dict(write="false"), dict(write=True, manifest_sha256="a"*64),
                     dict(manifest_sha256="../"), dict(manifest_sha256=123)):
            with self.assertRaisesRegex(ValueError, "invalid_bounds_operation"):
                job.run(self.s, **args)
