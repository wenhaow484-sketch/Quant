from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core import minute_resolution as res
from quant_core.infra.artifacts import json_new
from quant_core.infra.hashing import fingerprint, sha256
from quant_core.infra.publication import PublicationReader, write_object
import test_minute_crosscheck as fixtures

DAY, CODE = fixtures.DAY, fixtures.CODE


def example(cny=12000.76):
    item = fixtures.item()
    item.update(price_conflicts=["plain", "post"], decision="needs_independent_review",
                raw_minute_amount_differences=0, raw_minute_count_differences=0,
                daily_cny=cny, first_count_or_amount_difference=None)
    plain = item["adjustments"]["plain"]
    plain.update(raw_rows=240, coverage_rows=240, leading_empty_minutes=1, reasons=[], remaining_differences=[],
                 tolerance=1e-6, suffix_ohlc=plain["traded_ohlc"], shares_verified=True, cny_verified=True)
    post = deepcopy(plain)
    post.update(tolerance=0.000051, frozen_open_close={k: plain["traded_ohlc"][k] for k in ("open", "close")})
    item["adjustments"]["post"] = post
    item["suggested_daily_ohlc"] = dict(plain=plain["traded_ohlc"], post=post["traded_ohlc"])
    refs = {res.cross.MARKET: dict(values={CODE: fixtures.DAILY | dict(amt=cny)}, receipt={}),
            res.cross.BASIC: dict(values={CODE: {res.traded.COUNT: 50}}, receipt={})}
    result = res.cross.compare(item, refs)
    return item, result


def proof(fraction=False):
    values = [50.] * 240
    post = values.copy()
    if fraction:
        post[0], post[-1] = 49.98, 50.02
    sources = {a: {CODE: (dict(receipt={"hash": a}), pd.DataFrame(dict(amount=v)))}
               for a, v in (("plain", values), ("post", post))}
    return res._integer_proof(sources, CODE)


class ResolutionTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.s = SimpleNamespace(warehouse=root, reports=root / "reports", state=root / "state")

    def test_strict_floor_proof_retains_previous_rejection_and_no_minute_edit(self):
        item, row = example()
        original = deepcopy((item, row))
        out = res._classify(item, row, proof())
        self.assertEqual(out["level"], res.FLOOR)
        self.assertEqual(out["daily_minus_raw_cents"], 76)
        self.assertEqual(out["daily_evidence"]["amount_cents"], 1200076)
        self.assertEqual(out["previous_decision"], "quarantined")
        self.assertFalse(out["research_ready"])
        self.assertEqual(out["minute_status"], "unchanged")
        self.assertEqual((item, row), original)
        self.assertEqual(res._summarize([out], 2)["newly_explained"], 1)
        self.assertEqual(res._classify(*example(12000), None)["level"], res.EXACT)

    def test_no_tolerance_or_unverified_integer_shortcut(self):
        item, row = example()
        for evidence in (None, proof(True), {"plain": proof()["plain"]}):
            self.assertIsNone(res._classify(item, row, evidence)["daily_evidence"])
        for k, v in [("volume", 999), ("amt", 12000.75), ("amt", 12000.7600001), ("close", 11.0000001)]:
            changed = deepcopy(row)
            changed["ifind_quote"][k] = v
            with self.subTest(field=k):
                self.assertIsNone(res._classify(item, changed, proof())["daily_evidence"])
        for k, v in [("daily_count_match", False), ("post_trades", 51), ("volume_match", False)]:
            self.assertIsNone(res._classify(item, row | {k: v}, proof())["daily_evidence"])
        self.assertIsNone(res._classify(*example(11999.8), proof())["daily_evidence"])
        self.assertEqual(res._classify(*example(12000.32), proof(True))["level"], "prior_daily_rule_only")

    def test_display_and_last_trade_cases_never_receive_aggregate_values(self):
        item, row = example(12000)
        row["category"] = "close_difference"
        row["diagnostic_traded_ohlc"] = row["daily_ohlc"] | dict(close=10.9)
        row["decision"] = "quarantined"
        first = res._classify(item, row, None)
        self.assertEqual(first["level"], "last_trade_differs_from_display")
        self.assertEqual(first["close_impact"]["traded_minus_daily"], -0.1)
        item["adjustments"]["plain"]["sum_vol"] = 900
        row["plain_trades"] = 45
        second = res._classify(item, row, None)
        self.assertEqual(second["level"], "plain_activity_shortfall")
        row["ifind_quote"]["close"] = 11.1
        third = res._classify(item, row, None)
        self.assertEqual(third["level"], "daily_close_disagreement")
        self.assertTrue(all(x["daily_evidence"] is None for x in (first, second, third)))
        self.assertEqual(res._summarize([first, second, third], 100)["close_daily_equal"], 2)
        self.assertEqual(res._classify(item, row | dict(category="other_gap"), None)["level"],
                         "separate_minute_gap")

    def _source(self):
        item, _ = example(12000)
        return dict(reader=PublicationReader(self.s), version="a"*64, manifest={"sha256": "b"*64},
                    scope={"security_days": 1}, prior={}, items=[item],
                    batches=[[res.cross.request(DAY, [CODE], e) for e in res.cross.ENDPOINTS]])

    def _receipt(self, source, *, complete):
        batch, = source["batches"]
        known = {}
        if complete:
            for task in batch:
                folder = res.cross.request_dir(self.s, task)
                json_new(folder / "attempt.json", dict(request=task))
                ref = write_object(self.s, folder / "receipts", dict(
                    endpoint=task["endpoint"], query=task["query"], observed_at="2021-01-01T01:01:01+00:00",
                    result=fixtures.payload(task["endpoint"])))
                json_new(folder / "confirmed.json", ref)
                known[fingerprint(task)] = res.cross.cached(self.s, source["reader"], task)
        rows = res.cross.reconcile(source, known)
        obj = dict(contract=res.cross.CONTRACT, source=source["manifest"], source_version=source["version"],
                   rules={Path(m.__file__).name: sha256(m.__file__) for m in (res.cross, res.run)},
                   registered_scope=source["scope"], research_ready=False, replaces_minutes=False,
                   finished_at="2021-01-02T00:00:00+00:00", unconfirmed=[], blocked_by=None,
                   status="processed" if complete else "checkpoint", rows=rows, summary=res.cross.summary(rows))
        folder = self.s.reports / res.cross.FOLDER / "runs" / source["version"]
        return write_object(self.s, folder, obj)

    def test_later_receipts_cannot_complete_the_older_preview(self):
        source = self._source()
        first = self._receipt(source, complete=False)
        final = self._receipt(source, complete=True)
        self.assertFalse(res._bound_receipt(self.s, source, first["sha256"])[2])
        self.assertTrue(res._bound_receipt(self.s, source, final["sha256"])[2])
        with patch.object(res.cross, "load_source", return_value=source):
            with self.assertRaisesRegex(ValueError, "preview_only"):
                res.resolve(self.s, "a"*64, "b"*64, first["sha256"], write=True)
        self.assertFalse((self.s.reports / res.KIND / "resolution_v1").exists())

    def test_rehashed_edited_receipt_or_swapped_reference_fails(self):
        source = self._source()
        ref = self._receipt(source, complete=True)
        path = source["reader"].file(ref)
        for kind in ("amount", "reference", "source"):
            doc = json.loads(path.read_bytes())
            if kind == "amount":
                doc["rows"][0]["ifind_quote"]["amt"] += 1
            elif kind == "reference":
                doc["rows"][0]["receipts"][res.cross.MARKET]["sha256"] = "0"*64
            else:
                doc["source"]["sha256"] = "c"*64
            changed = write_object(self.s, path.parent, doc)
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                res._bound_receipt(self.s, source, changed["sha256"])

    def test_publish_once_and_verify_exact_content(self):
        row = res._classify(*example(), proof())
        base = dict(version="a"*64, summary=res._summarize([row], 1), research_ready=False)
        with self.assertRaisesRegex(ValueError, "changed_input"):
            def stale():
                raise ValueError("changed_input")
            res._publish(self.s, base, [row], stale)
        self.assertFalse(list(self.s.reports.rglob("manifest.json")))
        first = res._publish(self.s, base, [row], lambda: None)
        again = res._publish(self.s, base, [row], lambda: None)
        self.assertEqual(first["manifest"], again["manifest"])
        self.assertTrue(again["reused"])
        path = PublicationReader(self.s).file(first["evidence"])
        path.write_bytes(b"tampered isolated evidence")
        with self.assertRaises(ValueError):
            res._publish(self.s, base, [row], lambda: None)

    def test_cli_requires_full_write_flag(self):
        script = Path(__file__).resolve().parents[1] / "scripts/minute_resolution.py"
        result = subprocess.run([sys.executable, "-B", str(script), "--version", "a"*64,
                                 "--manifest-sha256", "b"*64, "--receipt-sha256", "c"*64, "--wri"],
                                capture_output=True)
        self.assertEqual(result.returncode, 2, result.stderr)
