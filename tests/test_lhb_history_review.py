"""只用合成样本验证历史回放、原始凭证和分类边界。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core import lhb_history_review as report
from quant_core.infra.artifacts import file_reference
from quant_core.infra.parquet import parquet_new
from quant_core.infra.publication import write_object
from quant_core.lhb_catalog import publish_month
from quant_core.lhb_source import DETAIL, FIELDS, LIST, parameters


DAY = "2025-01-02"
CODE = "000001.SZ"


def event(kind="T", key="event"):
    return dict(trade_date=DAY, stock_code=CODE, security_id="stable", type=kind, event_id=key,
                reason="同文", start_date=DAY, end_date=DAY, amount=123456, volume=25000, quality="ok")


def ranked(e):
    return [dict(e, event_match="matched", row_kind="ranked_seat", side=side, rank=rank,
                 agency="相同名称", b_value=12 if side == "buy" else None, s_value=3 if side == "sell" else None)
            for side in ("buy", "sell") for rank in range(1, 6)]


def status(e, seats):
    return report.classify_day([e], seats)[0][0]["status"]


class EventReviewTests(unittest.TestCase):
    def test_exact_ranks_preserve_same_name_and_blank_opposite_amount(self):
        e = event()
        rows = ranked(e)
        self.assertEqual(status(e, rows), "ranked_complete")
        self.assertEqual(status(e, rows[:-1]), "partial_ranks")
        self.assertEqual(status(e, rows[:-1] + [rows[0]]), "invalid_ranks")
        self.assertEqual(status(e, rows + [rows[0]]), "invalid_ranks")
        for value in (None, -1, float("nan"), float("inf")):
            self.assertEqual(status(e, [dict(rows[0], b_value=value)] + rows[1:]), "ranked_amount_missing")
        self.assertEqual(status(e, rows[:-1] + [dict(rows[-1], agency=" ")]), "invalid_detail")

    def test_placeholder_does_not_count_as_seat_or_hide_partial_group(self):
        e = event()
        ph = dict(e, event_match="matched", row_kind="source_placeholder", quality="seat_fields_unavailable")
        self.assertEqual(status(e, [ph]), "no_exact_detail")
        self.assertEqual(status(e, ranked(e)[:-1] + [ph]), "partial_ranks")
        groups, loose = report.classify_day([e], ranked(e) + [ph])
        self.assertEqual(groups[0]["status"], "ranked_complete")
        self.assertEqual(groups[0]["placeholders"], [ph])
        self.assertEqual(len(groups[0]["details"]), 10)
        self.assertFalse(loose)

    def test_cumulative_classification_and_margin_remain_separate(self):
        e = event("GCJ1X")
        labels = ["自然人", "中小投资者", "其他自然人", "机构", "深股通"]
        rows = [dict(e, event_match="matched", row_kind="cumulative", side="cum", rank=i,
                     agency=label, b_value=1, s_value=0) for i, label in enumerate(labels)]
        self.assertEqual(status(e, rows), "categories_complete")
        self.assertEqual(status(e, rows[:-1]), "categories_incomplete")
        self.assertEqual(status(e, rows[:-1] + [dict(rows[-1], s_value=None)]), "categories_incomplete")
        self.assertEqual(status(e, rows + [ranked(e)[0]]), "categories_incomplete")
        for kind, side in (("VB050", "buy"), ("VM050", "sell")):
            e = event(kind)
            self.assertEqual(status(e, [r for r in ranked(e) if r["side"] == side]), "one_sided_margin")

    def test_mismatched_types_stay_unassigned_and_ambiguous_rows_survive(self):
        e = event("CP000")
        loose = [dict(r, event_match="no_matching_event", event_id=None) for r in ranked(event("CL000"))]
        groups, unmatched = report.classify_day([e], loose)
        self.assertEqual(groups[0]["status"], "type_conflict")
        self.assertFalse(groups[0]["details"])
        self.assertEqual(loose, unmatched)
        self.assertEqual(status(e, [dict(loose[0], event_match="ambiguous")]), "no_exact_detail")
        self.assertEqual(status(e, [dict(loose[0], security_id="other")]), "no_exact_detail")
        with self.assertRaisesRegex(ValueError, "wrong_link"):
            status(e, ranked(event("CL000")))
        with self.assertRaisesRegex(ValueError, "orphan_link"):
            status(e, ranked(event("CL000", "other")))

    def test_rounded_pair_is_only_a_lead_and_never_allocates_other_seats(self):
        x, y = event("LCC12", "x"), dict(event("L0C15", "y"), amount=120000, volume=30000)
        groups, _ = report.classify_day([x, y], ranked(y))
        self.assertEqual([g["status"] for g in groups], ["possible_rounded_duplicate", "ranked_complete"])
        self.assertEqual(groups[0]["candidate"]["amount"]["difference"], -3456)
        self.assertEqual([len(g["details"]) for g in groups], [0, 10])
        for changes in ({"amount": 119999}, {"volume": 20000}, {"start_date": "2024-12-31"},
                        {"trade_date": "2025-01-03"}, {"security_id": "wrong"}, {"type": "G0C15"}):
            alternative = y | changes
            groups, _ = report.classify_day([x, alternative], [])
            self.assertEqual(groups[0]["status"], "no_exact_detail")


class ReplayTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.settings = SimpleNamespace(warehouse=root, state=root / "state", core=root / "core",
                                        data_root=root, raw=root / "raw", reports=root / "reports")
        self.settings.state.mkdir()
        self.settings.raw.mkdir()
        roster = pd.DataFrame({"stock_code": [CODE], "security_id": ["stable"], "trade_date": [DAY]})
        universe = dict(kind="auction", expected=1, ref=self._doc(dict(
            trade_date=DAY, expected=1, data=self._table("pool", roster))))
        common = (CODE, DAY.replace("-", ""), "T", "同文")
        events = [common + (123, 456, None, None, None, None, common[1], common[1])]
        ph = [common + (None,) * 5]
        ranks = [common + (r["side"], r["rank"], r["agency"], r["b_value"], r["s_value"])
                 for r in ranked(event())]
        self.spec = dict(universe=universe, receipts={LIST: self._receipt(LIST, events),
                                                      DETAIL: self._receipt(DETAIL, ph)},
                         supplements={DETAIL: [self._receipt(DETAIL, ranks, [CODE])]})
        capture = self._doc(dict(month=DAY[:7], days={DAY: self.spec}, pilot={"synthetic": True}))
        publish_month(self.settings, DAY[:7], capture)
        plan = patch.object(report, "plan", return_value=dict(days={DAY: universe, "2025-01-03": universe}))
        plan.start()
        self.addCleanup(plan.stop)

    def _doc(self, data):
        return write_object(self.settings, self.settings.reports / "samples", data)

    def _table(self, name, frame):
        path = self.settings.raw / (name + ".parquet")
        parquet_new(frame, path)
        return file_reference(self.settings, path)

    def _receipt(self, method, rows, symbols=None):
        ref = self._table(method + ("-batch" if symbols else ""), pd.DataFrame(rows, columns=FIELDS[method]))
        return self._doc(dict(method=method, params=parameters(method, DAY, symbols), rows=len(rows),
                              data=ref, wire=ref, wire_bytes=(self.settings.warehouse / ref["path"]).stat().st_size,
                              observed_at="2026-01-01T00:00:00+00:00"))

    def check(self):
        return report.review(self.settings, first=DAY, last="2025-01-03", detail=True)

    def test_replays_all_rows_without_publication_and_keeps_unpublished_day(self):
        before = {p: p.stat().st_mtime_ns for p in self.settings.warehouse.rglob("*") if p.is_file()}
        with patch("quant_core.lhb_source.LhbProvider.receive", side_effect=AssertionError("network")):
            result = self.check()
        json.dumps(result, allow_nan=False)
        self.assertEqual(result["missing"], ["2025-01-03"])
        self.assertEqual(result["strict_days"]["empty_or_incomplete"]["denominator"], 2)
        self.assertEqual(result["counts"]["receipts"], 3)
        self.assertEqual(result["counts"]["details"], 11)
        self.assertEqual(result["events"]["ranked_complete"]["count"], 1)
        self.assertEqual(result["placeholders"]["ranked_complete"]["denominator"], 1)
        self.assertEqual(result["exceptions"][0]["detail_refs"],
                         {self.spec["supplements"][DETAIL][0]["sha256"]: list(range(10))})
        self.assertFalse(result["preopen_eligible"])
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.settings.warehouse.rglob("*") if p.is_file()})

    def test_content_tamper_fails_closed(self):
        (self.settings.raw / (DETAIL + "-batch.parquet")).write_bytes(b"tampered fixture")
        with self.assertRaises(ValueError):
            self.check()

    def test_different_published_amount_rejected_even_with_same_count(self):
        def altered(*args, **kwargs):
            data = query(*args, **kwargs)
            data["events"][0]["amount"] += 1
            return data

        query = report.query
        with patch.object(report, "query", side_effect=altered):
            with self.assertRaisesRegex(ValueError, "replay_mismatch"):
                self.check()

    def test_changed_selection_is_rejected(self):
        refs = report.manifest_refs(self.settings, DAY, DAY)
        with patch.object(report, "manifest_refs", side_effect=[refs, {}]):
            with self.assertRaisesRegex(ValueError, "release_changed"):
                self.check()
