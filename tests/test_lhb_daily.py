from contextlib import nullcontext
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from quant_core import lhb_daily
from quant_core.lhb_source import DETAIL, LIST


class DailyLhbTests(TestCase):
    def setUp(self):
        self.events = [{"event_id": "event"}]
        self.seats = [
            dict(
                event_id="event",
                event_match="matched",
                row_kind="ranked_seat",
                side=side,
                rank=rank,
                b_value=1 if side == "buy" else None,
                s_value=1 if side == "sell" else None,
            )
            for side in ("sell", "buy")
            for rank in range(1, 6)
        ]
        self.cover = [
            dict(
                method=method,
                target_rows=n,
                state="received",
                flagged_rows=0,
                missing_identity=0,
                placeholder_rows=0,
                unmatched_rows=0,
                ambiguous_rows=0,
                supplement_conflicts=0,
            )
            for method, n in ((LIST, 1), (DETAIL, 10))
        ]

    def test_accept_both_directions_and_allow_undisclosed_opposite_amount(self):
        self.assertEqual(lhb_daily.acceptance(self.cover, self.events, self.seats), "accepted")
        self.seats[0]["s_value"] = None
        self.assertEqual(lhb_daily.acceptance(self.cover, self.events, self.seats), "ranked_amount_missing")

    def test_severe_disclosure_requires_exact_and_complete_investor_categories(self):
        for start, code, connect in [(0, "600001.SH", "沪股通"), (1, "000001.SZ", "深股通")]:
            event = dict(event_id="e", type="GCA1X", stock_code=code)
            rows = [dict(**event, event_match="matched", row_kind="cumulative", side="cum",
                         rank=i, agency=label, b_value=12, s_value=0)
                    for i, label in enumerate(["自然人", "中小投资者", "其他自然人", "机构", connect], start)]
            def check(group):
                cover = [self.cover[0], self.cover[1] | {"target_rows":len(group)}]
                return lhb_daily.acceptance(cover, [event], group)
            self.assertEqual(check(rows), "accepted")
            self.assertEqual(check(rows[:-1]), "investor_categories_incomplete")
            for change in (dict(agency="机构"), dict(b_value=float("nan")), dict(s_value=-1),
                           dict(rank=start), dict(stock_code="000003.SZ"), dict(side="sell")):
                self.assertNotEqual(check(rows[:-1] + [rows[-1] | change]), "accepted")
            self.assertNotEqual(check(rows + [self.seats[0] | {"event_id":"e"}]), "accepted")
            event["type"] = "ordinary"
            self.assertEqual(check(rows), "unexpected_investor_categories")

    def test_unknown_empty_or_partial_or_duplicate_cannot_be_accepted(self):
        self.assertEqual(lhb_daily.acceptance([], [], []), "missing_interface")
        self.assertEqual(
            lhb_daily.acceptance(
                [self.cover[0], self.cover[1] | {"state": "empty_unverified"}], self.events, []
            ),
            "empty_or_incomplete",
        )
        self.assertEqual(
            lhb_daily.acceptance(
                [self.cover[0], self.cover[1] | {"target_rows": 9}], self.events, self.seats[1:]
            ),
            "rank_list_incomplete",
        )
        self.seats[-1]["rank"] = 1
        self.assertEqual(lhb_daily.acceptance(self.cover, self.events, self.seats), "duplicate_seat_rank")

    def test_existing_accepted_day_reuses_release_without_calls(self):
        expected = dict(day="2026-12-02", state="accepted", events=77, seats=770)
        with (
            patch.object(lhb_daily, "session", return_value=nullcontext()),
            patch.object(lhb_daily, "read_day", return_value=expected),
            patch.object(lhb_daily, "Collector") as collector,
        ):
            self.assertEqual(lhb_daily.update_day(None, "2026-12-02"), expected)
            collector.assert_not_called()

    def test_retry_refreshes_previously_empty_capture_and_publishes_only_accepted(self):
        day = "2026-12-02"
        frozen = dict(first=day, last=day, days={day: {}})
        complete = dict(day=day, state="accepted", events=1, seats=10)
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "2026-12.json").write_text('{"path":"old"}', encoding="utf-8")
            with (
                patch.object(lhb_daily, "session", return_value=nullcontext()),
                patch.object(lhb_daily, "read_day", side_effect=[dict(state="missing_interface"), complete]),
                patch.object(lhb_daily, "plan", return_value=frozen),
                patch.object(lhb_daily, "capture_index", return_value=path),
                patch.object(lhb_daily, "check_capture", side_effect=["empty_or_incomplete", "accepted"]),
                patch.object(lhb_daily, "Collector") as collector,
                patch.object(lhb_daily, "collect_history", return_value=[("2026-12", "fresh")]) as collect,
                patch.object(lhb_daily.lhb_catalog, "publish_month") as publish,
            ):
                self.assertEqual(lhb_daily.update_day(None, day), complete)
                collect.assert_called_once_with(None, frozen, collector.return_value, refresh=True)
                publish.assert_called_once_with(None, "2026-12", "fresh")
