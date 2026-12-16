"""Offline generated examples only. No live catalog, SDK or HTTP calls."""

from contextlib import ExitStack
from datetime import datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quant_core import minute_day_review as job, minute_day_review_checks as check
from quant_core import minute_day_review_source as source, minute_snapshot_review as snaps
from quant_core.infra.artifacts import file_reference
from quant_core.infra.hashing import fingerprint, sha256
from quant_core.infra.locking import exclusive_file_lock, LockHeldError
from quant_core.infra.database import memory_database
from quant_core.infra.parquet import quote
from quant_core.infra.publication import PublicationReader

DAY = source.DAY
AT = "2024-01-01T12:02:31.000023+00:00"


def setUpModule():
    # Two trades in an artificial price range. Pin the independent expected values for this fixture only.
    expected = fingerprint([[1210, 1210, 1200, 1200], [1200] * 4, 2, 300, 361000, 360984])
    swap = patch.object(source.store, "OPENING_DIGEST", expected)
    swap.start()
    unittest.addModuleCleanup(swap.stop)


def sample(index):
    code = source.CODES[index]
    req = snaps.task(index)
    labels = check.minute.session(DAY).strftime("%Y-%m-%d %H:%M:%S").tolist()
    rows, points = [], []
    totals = {k: dict(amount_cents=0, volume=0) for k in check.SIDES}
    count = 0
    for n, t in enumerate(labels):
        if index == 0:
            active = n in (6, 9)
            price = 12.00
        else:
            active = n > 0
            price = 10
        p = dict.fromkeys(check.PRICES, price)
        p.update(volume=100 if active else 0, amount=check.cents(price) if active else 0)
        if index == 0 and n == 6:
            p.update(open=12.10, high=12.10, volume=300, amount=3610)
        q = p.copy()
        if index == 0 and n == 6:
            q.update(open=12.00, high=12.00, amount=3609.84)
        if index == 0 and n == 9:
            q.update(amount=1199.86)
        if index == 1 and n in (1, 2, 3):
            q.update(amount={1: 1000.5, 2: 999, 3: 1000.5}[n])
        p.update(num_trades=2 if index == 0 and n == 6 else int(active))
        count += p["num_trades"]
        row = dict(panda=p, ifind=q, time=t)
        for tag in check.SIDES:
            totals[tag]["volume"] += row[tag]["volume"]
            totals[tag]["amount_cents"] += check.cents(row[tag]["amount"])
            row[tag + "_total"] = totals[tag].copy()
        rows.append(row)
        if (index == 0 and n == 6) or (index == 1 and active):
            offsets = (-10, 2) if index == 0 else ((0,) if n == 239 else (-1,))
            for seconds in offsets:
                when = str(datetime.fromisoformat(t) + timedelta(seconds=seconds))
                points.append(
                    dict(
                        time=when,
                        open=p["open"],
                        high=p["high"],
                        low=p["low"],
                        latest=p["close"],
                        amount=totals["ifind"]["amount_cents"] / 100,
                        volume=totals["ifind"]["volume"],
                    )
                )
    daily = (
        dict(open=12.10, high=12.10, low=12.00, close=12.00) if index == 0 else dict.fromkeys(check.PRICES, 10)
    )
    item = dict(
        frozen_ohlc=daily,
        plain_trades=count,
        ifind_daily_trades=count,
        daily_evidence=dict(
            plain_ohlc=daily,
            num_trades=count,
            shares=totals["panda"]["volume"],
            amount_cents=totals["panda"]["amount_cents"],
        ),
    )
    quote_day = daily | dict(volume=totals["panda"]["volume"], amt=totals["panda"]["amount_cents"] / 100)
    case = dict(minutes=rows, daily=quote_day, sources=dict(daily_count=count))
    table = dict(
        thscode=code,
        time=[p["time"] for p in points],
        table={k: [p[k] for p in points] for k in snaps.FIELDS},
    )
    result = dict(tables=[table], dataVol=len(points) * 6, errorcode=0)
    decision = snaps.assess(req, case, result)
    refs = dict(
        panda_receipt_sha256="a" * 64,
        ifind_receipt_sha256="b" * 64,
        snapshot_reply_sha256="c" * 64,
        snapshot_received_at=AT,
        panda_observed_at=AT,
        ifind_observed_at=AT,
    )
    return code, case, item, decision, snaps.ticks(req, result), refs


class Measurement(unittest.TestCase):
    def test_cent_exact_interval_separate_threshold(self):
        for amount, delta in ((10, 0), (10.01, 1), (9.99, 1), (11, 100), (8.99, 101)):
            b = check.bounds(dict(low=10, high=10, volume=1, amount=amount))
            self.assertEqual(b["outside_cents"], delta)
            self.assertEqual(b["outside_exact"], delta > 0)
            self.assertEqual(b["outside_over_one_yuan"], delta > 100)
            self.assertEqual(b["above_upper_cents"] + b["below_lower_cents"], delta)
        with self.assertRaises(ValueError):
            check.bounds(dict(low=10, high=10, volume=1, amount=10.001))

    def test_first_window_keeps_both_sources_and_does_not_extend(self):
        cov, rows, ticks, summary = check.inspect(*sample(0))
        self.assertEqual(len(rows), 240)
        self.assertEqual(len(ticks), 2)
        self.assertEqual((rows[6]["panda_open"], rows[6]["ifind_open"]), (12.10, 12.00))
        self.assertEqual(rows[6]["panda_minus_snapshot_cents"], 16)
        self.assertEqual(rows[6]["ifind_minus_snapshot_cents"], 0)
        self.assertEqual(rows[6]["panda_outside_cents"], 0)
        self.assertGreater(rows[6]["ifind_outside_cents"], 100)
        self.assertIsNone(rows[7]["snapshot_time"])
        self.assertEqual(summary["ifind_day_minus_minute_amount_cents"], 30)
        self.assertFalse(cov["research_ready"] or cov["minute_eligible"] or cov["execution_eligible"])

    def test_empty_first_239_observed_and_two_tie_directions(self):
        cov, rows, ticks, stats = check.inspect(*sample(1))
        self.assertEqual(rows[0]["snapshot_scope"], "unobserved_zero_activity")
        self.assertIsNone(rows[0]["snapshot_cumulative_open"])
        self.assertEqual(stats["observed_endpoints"], 239)
        self.assertEqual(stats["largest_abs_cumulative_gap_cents"], 50)
        self.assertEqual(stats["largest_abs_minute_gap_cents"], 100)
        self.assertEqual((stats["observed_minus_50"], stats["observed_plus_50"]), (1, 1))
        self.assertEqual(rows[-1]["snapshot_age_seconds"], 0)
        self.assertTrue(all(not r["minute_eligible"] for r in rows + ticks))
        self.assertEqual(cov["daily_num_trades"], 239)

    def test_changed_opening_anchor_fails_even_with_matching_sources(self):
        row = sample(0)[1]["minutes"][6]
        self.assertTrue(check.opening_matches(row))
        for key in ("panda", "ifind", "panda_total", "ifind_total"):
            row[key]["volume"] += 1
        self.assertFalse(check.opening_matches(row))

    def test_first_price_bracketing_requires_both_sides(self):
        parts = sample(0)
        parts[4].pop()
        with self.assertRaisesRegex(ValueError, "missing_first_window"):
            check.inspect(*parts)
        parts = sample(0)
        parts[4][-1]["ohlc"][1] = 12.15
        with self.assertRaisesRegex(ValueError, "missing_first_window"):
            check.inspect(*parts)

    def test_reject_wrong_label_volume_or_later_prices(self):
        for field in ("clock", "volume", "price", "count"):
            parts = sample(0)
            row = parts[1]["minutes"][9]
            if field == "clock":
                row["time"] = parts[1]["minutes"][8]["time"]
            elif field == "volume":
                row["ifind"]["volume"] += 1
            elif field == "price":
                row["ifind"]["high"] += 0.01
            else:
                row["panda"]["num_trades"] += 1
            with self.subTest(field=field), self.assertRaises(ValueError):
                check.inspect(*parts)

    def test_missing_snapshot_or_changed_cumulative_high(self):
        for field in ("age", "none", "high"):
            parts = sample(1)
            selected = parts[3]["rows"][72]
            if field == "age":
                selected["age_seconds"] = 0
            elif field == "none":
                selected["snapshot"] = None
            else:
                selected["snapshot"]["ohlc"][1] += 1
            with self.subTest(field=field), self.assertRaises(ValueError):
                check.inspect(*parts)

    def test_reject_amount_above_fifty_cumulative_and_bad_day(self):
        parts = sample(1)
        first = parts[1]["minutes"][1]
        first["ifind"]["amount"] = 1000.51
        first["ifind_total"]["amount_cents"] += 1
        with self.assertRaisesRegex(ValueError, "amount_bound_failed"):
            check.inspect(*parts)
        parts = sample(0)
        parts[2]["ifind_daily_trades"] += 1
        with self.assertRaisesRegex(ValueError, "unreconciled_daily"):
            check.inspect(*parts)


class Publishing(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.s = SimpleNamespace(warehouse=root, reports=root / "reports")
        self.cases = [sample(0), sample(1)]
        self.confirm = lambda: None
        stack.enter_context(
            patch.object(source, "load", side_effect=lambda *args: ({}, self.cases, self.confirm))
        )

    def test_all_tables_read_back_and_existing_immutable(self):
        plan = job.run(self.s)
        self.assertEqual(plan["status"], "plan")
        self.assertFalse(self.s.reports.exists())
        pub = job.run(self.s, write=True)
        self.assertEqual(pub["version"], plan["version"])
        ref = pub["manifest"]
        self.assertEqual(job.run(self.s, manifest_sha256=ref["sha256"])["status"], "verified")
        self.assertEqual(job.run(self.s, write=True)["manifest"], ref)
        self.assertEqual(pub["summary"]["rows"], dict(coverage=2, observations=480, snapshots=241))
        self.assertFalse(list(self.s.reports.rglob("current.json")))

    def test_unverified_source_blocks_publication(self):
        def fail():
            raise ValueError("source_changed")

        self.confirm = fail
        with self.assertRaisesRegex(ValueError, "source_changed"):
            job.run(self.s, write=True)
        self.assertFalse(list(self.s.reports.rglob("manifest.json")))
        self.confirm = lambda: None
        self.assertEqual(job.run(self.s, write=True)["status"], "published")

    def test_single_corrupt_observation_rehashed_refused(self):
        ref = job.run(self.s, write=True)["manifest"]
        doc = PublicationReader(self.s).json(ref)
        src = self.s.warehouse / doc["files"]["observations"]["path"]
        tmp = src.parent / "alternate.parquet"
        with memory_database() as db:
            db.execute(
                f"""copy (select * replace(case when panda_open=12.10 then 12.00 else panda_open end as panda_open)
                from read_parquet(?)) to {quote(tmp)} (format parquet)""",
                [str(src)],
            )
        target = src.parent / ("observations-" + sha256(tmp) + ".parquet")
        tmp.rename(target)
        doc["files"]["observations"] = file_reference(self.s, target)
        doc.pop("payload_sha256")
        doc["payload_sha256"] = fingerprint(doc)
        (src.parent / "manifest.json").write_text(json.dumps(doc), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "row_mismatch"):
            job.run(self.s, write=True)

    def test_writer_lock_and_detached_digest(self):
        with (
            exclusive_file_lock(self.s.reports / job.FOLDER / "writer.lock"),
            self.assertRaises(LockHeldError),
        ):
            job.run(self.s, write=True)
        job.run(self.s, write=True)
        with self.assertRaisesRegex(ValueError, "hash_mismatch"):
            job.run(self.s, manifest_sha256="0" * 64)
        with self.assertRaises(ValueError):
            job.run(self.s, write=True, manifest_sha256="0" * 64)

    def test_incomplete_pair_not_published(self):
        self.cases.pop()
        with self.assertRaisesRegex(ValueError, "wrong_cases"):
            job.run(self.s, write=True)
        self.assertFalse(list(self.s.reports.rglob("manifest.json")))

    def test_explicit_write_cli(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "minute_day_review.py"
        for args in (["plan", "--write"], ["run"], ["run", "--wri"], ["verify"]):
            p = subprocess.run([sys.executable, "-B", str(script), *args], capture_output=True)
            self.assertEqual(p.returncode, 2)
