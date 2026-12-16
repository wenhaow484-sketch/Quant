"""Synthetic, isolated ordinary-minute publication and rejection cases."""

from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from quant_core import minute_intraday as compare, minute_matched as job
from quant_core import minute_matched_replay as source, minute_matched_tables as tables
from quant_core.infra.artifacts import file_reference
from quant_core.infra.database import memory_database
from quant_core.infra.hashing import fingerprint, sha256
from quant_core.infra.locking import exclusive_file_lock, LockHeldError
from quant_core.infra.parquet import quote
from quant_core.infra.publication import PublicationReader
import pandas as pd

CODE, DAY = "000001.SZ", "2020-09-18"

AT = DAY + "T10:05:11.000001+00:00"
DIGEST = "e" * 64


def case():
    grid = compare.session(DAY)
    prices = {k: 10 for k in compare.PRICE}
    frame = pd.DataFrame(
        dict(
            symbol=CODE,
            date=grid.strftime("%Y%m%d"),
            minute=grid.strftime("%H%M%S"),
            datetime=grid.strftime("%Y-%m-%d %H:%M:%S"),
            volume=100,
            amount=1000,
            num_trades=5,
            **prices,
        )
    )
    item = dict(
        day=DAY,
        stock_code=CODE,
        security_id=CODE,
        previous_review=False,
        category="leading_empty_quotes",
        ifind_quote=dict(**prices),
    )
    table = dict(thscode=CODE, time=grid.strftime("%Y-%m-%d %H:%M").tolist())
    item.update(
        level="daily_exact",
        daily_evidence={"shares": 23800},
        two_daily_sources_equal=True,
        raw_amount_cny=238000,
        raw_shares=23800,
        plain_trades=1190,
        ifind_daily_trades=1190,
        daily_minus_raw_cents=0,
    )
    item["ifind_quote"].update(volume=23800, amt=238000)
    frame.loc[[0, 6], ["num_trades", "amount", "volume"]] = 0
    frame.loc[0, compare.PRICE] = 11
    table["table"] = frame[list(compare.FIELDS)].to_dict("list")
    for k in compare.PRICE:
        table["table"][k][0] = None
    table["table"]["amount"][1] -= 0.23
    table["table"]["amount"][2] += 0.23
    result = compare.compare(item, frame, table, {})
    refs = dict(
        original_status="daily_price_difference",
        existing=False,
        leading_empty_minutes=1,
        panda_receipt_sha256=DIGEST,
        ifind_receipt_sha256="b" * 64,
        panda_observed_at=AT,
        ifind_observed_at=AT,
    )
    return item, result, refs, frame


class Decisions(unittest.TestCase):
    def test_matches_keep_original_amount_and_price_roles(self):
        with memory_database() as db, patch.object(tables, "TOTALS", {"matched": 1}):
            summary = tables.stage(db, [case()], DIGEST)
            self.assertEqual(
                (summary["active"], summary["leading_empty"], summary["later_empty"]), (238, 1, 1)
            )
            self.assertEqual(summary["amount_basis"], {"cumulative_nearest_yuan": 1})
            rows = db.execute("""select display_open,open,traded_open,has_trade,amount_cny,volume_shares,
                                 num_trades,research_ready from plain order by bar_time""").fetchall()
            self.assertEqual(rows[0], (11, None, None, False, 0, 0, 0, False))
            self.assertEqual(rows[1], (10, 10, 10, True, 1000, 100, 5, False))
            self.assertEqual(rows[6], (10, 10, None, False, 0, 0, 0, False))
            diffs = db.execute("""select panda_amount,ifind_amount,ifind_minus_panda_cents,
                    cumulative_gap_cents from differences order by bar_time""").fetchall()
            self.assertEqual(diffs, [(0, 0, 0, 0), (1000, 999.77, -23, -23), (1000, 1000.23, 23, 0)])

    def test_prior_never_inserted_even_when_matched(self):
        item, row, refs, frame = case()
        refs.update(existing=True, original_status="accepted")
        row["prior_review"] = item["previous_review"] = True
        self.assertEqual(tables._coverage(item, row, refs, None)["decision"], "existing")
        with self.assertRaisesRegex(ValueError, "unexpected_matched_bars"):
            tables._coverage(item, row, refs, frame)

    def test_rejection_reasons_for_both_recent_cases_and_close(self):
        item, row, refs, _ = case()
        row.update(status="disputed", matched_same_labels=False, amount_basis="different")
        self.assertEqual(tables._decision(item, row, refs), ("disputed", "minute_amount_rule"))
        row.update(amount_basis="exact", traded_price_differences=1)
        row["ifind_observed_day"]["price_differences"] = ["open", "high"]
        self.assertEqual(
            tables._decision(item, row, refs), ("disputed", "traded_price_differences,ifind_traded_ohlc")
        )
        row.update(
            status="close_quarantined", close_review={"evidence": "possible_missing_or_shifted_activity"}
        )
        self.assertIn("possible_missing_or_shifted_activity", tables._decision(item, row, refs)[1])

    def test_reject_unsafe_aggregate_or_amount_rule(self):
        for key, value in (
            ("amount_basis", "different"),
            ("activity_differences", 1),
            ("later_display_differences", 1),
            ("volume_differences", 1),
            ("comparable", False),
            ("security_id", "000002.SZ"),
            ("exact_clock", False),
        ):
            item, row, refs, _ = case()
            row[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                tables._decision(item, row, refs)

    def test_wrong_activity_or_clock(self):
        item, row, refs, frame = case()
        for changed in (
            frame.iloc[:-1],
            frame.iloc[::-1],
            frame.assign(num_trades=1),
            frame.assign(amount=0),
        ):
            with self.assertRaises(ValueError):
                tables._coverage(item, row, refs, changed)

    def test_partial_and_duplicate_scope_are_invalid(self):
        with memory_database() as db, self.assertRaisesRegex(ValueError, "wrong_matched_totals"):
            tables.stage(db, [case()], DIGEST)
        with (
            memory_database() as db,
            patch.object(tables, "TOTALS", {"matched": 2}),
            self.assertRaises(ValueError),
        ):
            tables.stage(db, [case(), case()], DIGEST)

    def test_raw_and_observation_binding(self):
        item, _, _, _ = case()
        raw = dict(receipt="r", data="data", observed_at=AT)
        reader = SimpleNamespace(json=lambda ref: dict(observed_at=AT, data="data", wire="wire"))
        item.update(independent_receipts={}, conflict_day={})
        proof = dict(panda_receipt="r")
        link = dict(receipt="e", evidence={})
        with self.assertRaisesRegex(ValueError, "observation_time"):
            source._observations(reader, item, proof, link, raw, source.stamp(DAY + "T10:00:00+00:00"))
        with self.assertRaisesRegex(ValueError, "raw_binding"):
            source._observations(reader, item, proof, link, raw | dict(data="other"), source.stamp(AT))


class Publish(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.s = SimpleNamespace(warehouse=root, reports=root / "reports")
        self.root = self.s.reports / job.FOLDER
        self.data = dict(manifest=dict(sha256=DIGEST), scope={})
        self.report = dict(rules={}, summary={}, finished_at=AT)
        self.confirm = lambda: None
        stack.enter_context(patch.object(tables, "TOTALS", {"matched": 1}))
        stack.enter_context(
            patch.object(
                source,
                "load",
                side_effect=lambda s: (self.data, dict(sha256=DIGEST), self.report, None, self.confirm),
            )
        )
        stack.enter_context(patch.object(source, "replay", side_effect=lambda *args: iter([case()])))

    def test_plan_read_only_publish_and_reuse(self):
        plan = job.run(self.s)
        self.assertEqual(plan["status"], "plan")
        self.assertFalse(self.s.reports.exists())
        pub = job.run(self.s, write=True)
        self.assertEqual(pub["version"], plan["version"])
        self.assertEqual(pub["status"], "published")
        self.assertFalse(pub["research_ready"] or pub["replaces_minutes"] or pub["executable"])
        ref = pub["manifest"]
        verified = job.run(self.s, manifest_sha256=ref["sha256"])
        self.assertEqual(verified["status"], "verified")
        self.assertEqual(job.run(self.s, write=True)["manifest"], ref)
        self.assertFalse(list(self.root.rglob("current.json")))

    def test_failed_confirmation_does_not_publish(self):
        def fail():
            raise ValueError("revised")

        self.confirm = fail
        with self.assertRaisesRegex(ValueError, "revised"):
            job.run(self.s, write=True)
        self.assertFalse(list(self.root.rglob("manifest.json")))
        self.confirm = lambda: None
        self.assertEqual(job.run(self.s, write=True)["status"], "published")

    def test_writer_lock_and_explicit_modes(self):
        with exclusive_file_lock(self.root / "writer.lock"), self.assertRaises(LockHeldError):
            job.run(self.s, write=True)
        for args in (dict(write=True, manifest_sha256=DIGEST), dict(write=1), dict(manifest_sha256="")):
            with self.assertRaises(ValueError):
                job.run(self.s, **args)

    def test_detached_hash_and_tamper_no_repair(self):
        ref = job.run(self.s, write=True)["manifest"]
        with self.assertRaisesRegex(ValueError, "manifest_sha256"):
            job.run(self.s, manifest_sha256="1" * 64)
        doc = PublicationReader(self.s).json(ref)
        path = self.s.warehouse / doc["files"]["plain"]["path"]
        path.write_bytes(b"invalid")
        with self.assertRaises(ValueError):
            job.run(self.s, write=True)
        self.assertEqual(path.read_bytes(), b"invalid")

    def test_readback_rejects_appended_empty_record(self):
        folder = self.s.warehouse
        folder.mkdir(parents=True, exist_ok=True)
        modified = folder / "padded.parquet"
        with memory_database(threads=1) as db:
            db.execute("""create table coverage as
                       select '2026-01-01' as trade_date, '000001.SZ' as stock_code, 'v' as version""")
            db.execute(f"""copy (select * from coverage union all select null,null,null)
                       to {quote(modified)} (format parquet)""")
            with self.assertRaisesRegex(ValueError, "readback_mismatch"):
                job._readback(db, modified, "coverage")

    def test_readback_rejects_swapped_one_row_with_same_schema(self):
        ref = job.run(self.s, write=True)["manifest"]
        saved = PublicationReader(self.s).json(ref)
        folder = (self.s.warehouse / ref["path"]).parent
        original = self.s.warehouse / saved["files"]["plain"]["path"]
        edited = folder / "mutated.parquet"
        with memory_database() as db:
            db.execute(
                f"""copy (select * replace(case when leading_empty then display_open else open end as open)
                     from read_parquet(?)) to {quote(edited)} (format parquet)""",
                [str(original)],
            )
        path = folder / ("plain-" + sha256(edited) + ".parquet")
        edited.rename(path)
        saved["files"]["plain"] = file_reference(self.s, path)
        saved.pop("payload_sha256")
        saved["payload_sha256"] = fingerprint(saved)
        (folder / "manifest.json").write_text(json.dumps(saved), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "readback_mismatch"):
            job.run(self.s, write=True)

    def test_cli_denies_implicit_writes(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "minute_matched.py"
        for args in (["run"], ["run", "--wri"], ["plan", "--write"], ["verify"]):
            result = subprocess.run([sys.executable, "-B", str(script), *args], capture_output=True)
            self.assertEqual(result.returncode, 2)


class Overlaps(unittest.TestCase):
    def test_cross_identity_and_old_publication(self):
        with TemporaryDirectory() as tmp, memory_database() as db:
            s = SimpleNamespace(warehouse=Path(tmp).resolve())

            def original(known, old, alias=False):
                inputs = {"opening_review": {"codes": [CODE]}} if known else {}
                v = fingerprint(inputs)
                common = f"'{CODE}' as security_id,'{DAY}'::date as trade_date,'plain' as adjustment,'1m' as frequency,'{v}' as version"
                status = "accepted" if known else "daily_price_difference"
                official = "000002.SZ" if alias else CODE
                queries = dict(
                    plain=f"select '{official}' as stock_code,{common},i bar_time from range({240 if old else 0}) t(i)",
                    coverage=f"select '{CODE}' as stock_code,{common},'{status}' as status",
                )
                files = {}
                for name, query in queries.items():
                    path = s.warehouse / f"{name}-{known}-{old}-{alias}.parquet"
                    db.execute(f"copy ({query}) to {quote(path)} (format parquet)")
                    files[name] = file_reference(s, path)
                manifest = dict(trade_date=DAY, inputs=inputs, version=v, files=files)
                pairs = {CODE: dict(security_id=CODE, previous_review=known)}
                return source._existing(db, PublicationReader(s), manifest, pairs)

            self.assertEqual(original(False, False), set())
            self.assertEqual(original(True, True), {CODE})
            for args in ((False, True), (True, False), (False, True, True)):
                with self.assertRaisesRegex(ValueError, "unexpected_existing"):
                    original(*args)
