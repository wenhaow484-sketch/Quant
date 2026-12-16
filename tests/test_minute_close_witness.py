"""All examples are synthetic and never contact a data service."""

from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from quant_core import minute_close_witness as witness
from quant_core import minute_close_witness_sources as sources


class FieldTests(TestCase):
    def setUp(self):
        self.data: dict = dict(
            external=dict(close=10, volume=100, amount=1000),
            plain=dict(close=12, volume=0, amount=0, num_trades=0),
            post=dict(amount=1000, num_trades=7, volume=99, close=55),
            frozen=dict(volume=1300, close=10, amt=13000),
            history=dict(volume=1300, close=10, amt=13000),
            totals=dict(plain_count=21, post_count=28, shares=1200, cents=1200000),
            daily_count=28,
            eligible=True,
        )

    def result(self, **updates):
        return witness.compare_fields(**(self.data | updates))

    def test_matched_amount_requires_an_observed_number_never_a_product_or_daily_difference(self):
        accepted = self.result()
        self.assertEqual(accepted["matched_external_amount_cents"], 100000)
        for value in (None, False, 999.99, 1000.001, float("inf")):
            r = self.result(external=self.data["external"] | dict(amount=value))
            self.assertIsNone(r["matched_external_amount_cents"])
            self.assertIn("amount_exact", r["failed"])

    def test_signed_cents_recorded_no_tolerance(self):
        for value, expected in ((12999.24, -76), (13000.74, 74), (12999.99, -1), (13000.01, 1)):
            quote = self.data["frozen"] | dict(amt=value)
            r = self.result(frozen=quote, history=quote)
            self.assertEqual(r["frozen_gap_minus_external_cents"], expected)
            self.assertIsNone(r["matched_external_amount_cents"])
            self.assertEqual(r["matched_external_shares"], 100)
            self.assertEqual(r["matched_external_close_cents"], 1000)

    def test_two_independent_sources_required_for_each_observed_field(self):
        for target in ["frozen", "history"]:
            for key, value, result in [
                ("volume", 1299, "shares"),
                ("amt", None, "amount_cents"),
                ("close", 10.01, "close_cents"),
            ]:
                row = self.result(**{target: self.data[target] | {key: value}})
                self.assertIsNone(row["matched_external_" + result])
                self.assertIsNone(row["matched_external_amount_cents"])

    def test_post_is_never_a_substitute_for_missing_external_or_ordinary_count(self):
        record = self.result()
        self.assertEqual(record["corroborated_post_count"], 7)
        self.assertIsNone(record["ifind_minute_count"])
        self.assertIsNone(record["ordinary_replacement_count"])
        for change in (
            dict(post=dict(amount=1000)),
            dict(post=dict(num_trades=6)),
            dict(daily_count=29),
            dict(daily_count=None),
            dict(daily_count=True),
        ):
            self.assertIsNone(self.result(**change)["corroborated_post_count"])
        self.assertIsNone(self.result(post=dict(num_trades=7, amount=999))["matched_external_amount_cents"])

    def test_changed_terminal_or_nonempty_original_quarantined(self):
        changes: list[dict] = [
            dict(eligible=False),
            dict(plain={}),
            dict(plain=self.data["plain"] | dict(num_trades=1)),
        ]
        for change in changes:
            row = self.result(**change)
            for key in (
                "matched_external_shares",
                "matched_external_close_cents",
                "matched_external_amount_cents",
                "corroborated_post_count",
            ):
                self.assertIsNone(row[key])


class ClockAndScopeTests(TestCase):
    def test_label_order_date_and_observation_time_cannot_move(self):
        d = "2026-09-11"
        finished = datetime.fromisoformat(d + "T18:00:00+08:00")
        for stamp in [d + "T14:59:59+08:00", d + "T18:00:01+08:00", d + "T15:00:00"]:
            with self.assertRaisesRegex(ValueError, "receipt_time"):
                sources._stamp(stamp, d, finished)
        labels = sources.minute_opening.session(d).strftime("%Y-%m-%d %H:%M").tolist()
        table = {k: [0] * 240 for k in sources.intraday.FIELDS}
        for times in [labels[:-1], labels[1:] + labels[:1], labels[:-1] + labels[-2:-1]]:
            with self.assertRaisesRegex(ValueError, "external_clock"):
                sources._external(dict(table=table, time=times), labels)

    def test_verify_pinned_before_consuming_any_report(self):
        with patch.object(sources.pilot, "verify", return_value=dict(status="incomplete")) as verify:
            with self.assertRaisesRegex(ValueError, "unverified_pilot"):
                witness.audit("settings")
            verify.assert_called_once_with("settings", sources.VERSION, sources.MANIFEST, sources.RECEIPT)

    def test_no_approval_if_verified_summary_and_ledger_disagree(self):
        with patch.object(
            sources, "replay", return_value=dict(rows=[], verification=dict(summary=dict(new={})))
        ):
            with self.assertRaisesRegex(ValueError, "pilot_counts"):
                witness.audit(None)

    def test_lunch_records_survive_even_if_their_net_is_zero(self):
        d = "2026-09-11"
        labels = sources.minute_opening.session(d).strftime("%Y-%m-%d %H:%M").tolist()
        plain = [dict(close=10, volume=100, amount=1000, num_trades=12) for _ in labels]
        post = [dict(amount=1000, num_trades=12) for _ in labels]
        external = [dict(close=10, volume=100, amount=1000) for _ in labels]
        plain[-1] = dict(close=11, volume=0, amount=0, num_trades=0)
        changes = {
            i: dict(time=labels[i], post_minus_plain_count=n, post_minus_plain_cents=n * 100)
            for i, n in [(119, 1), (120, -1), (239, 12)]
        }
        post[119].update(num_trades=13, amount=1001)
        post[120].update(num_trades=11, amount=999)
        quote = dict(close=10, volume=24000, amt=240000)
        tail = dict(
            offsetting_lunch_differences=True,
            missing_times=labels[-1:],
            other_different_minutes=0,
            evidence="possible_missing_or_shifted_activity",
        )
        comparison = dict(
            comparable=True,
            exact_clock=True,
            possible_missing_panda_times=labels[-1:],
            close_review=tail,
            differences=[],
            opening=dict(state="preserved"),
            ifind_observed_day=dict(price_differences=[], daily_minus_amount_cents=0),
        )
        item = dict(
            day=d,
            stock_code="synthetic",
            security_id="id",
            comparison=comparison,
            labels=labels,
            plain=plain,
            post=post,
            external=external,
            frozen=quote,
            history=quote,
            daily_count=2880,
            post_changes=changes,
            plain_source={},
            post_source={},
        )
        row = witness.measure(item)
        self.assertEqual([r["change"]["post_minus_plain_count"] for r in row["other_post_changes"]], [1, -1])
        self.assertEqual(row["status"], "isolated")
        self.assertFalse(row["research_ready"] or row["full_day_admitted"] or row["replaces_minutes"])
        self.assertEqual(witness.summarize([row])["lunch_cases"], 1)
        with self.assertRaisesRegex(ValueError, "terminal_time"):
            witness.measure(item | dict(labels=labels[:-1]))


class PublicationTests(TestCase):
    def test_read_only_by_default_and_immutable_deduplication(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = SimpleNamespace(warehouse=root, reports=root / "reports", state=root / "state")
            with patch.object(witness, "audit", return_value=dict(summary={}, rows=[], **witness.EXCLUSIONS)):
                self.assertFalse(witness.run(settings)["written"])
                with self.assertRaisesRegex(ValueError, "write_flag"):
                    witness.run(settings, write="false")
                self.assertEqual(list(root.iterdir()), [])
                first = witness.run(settings, write=True)
                self.assertEqual(first, witness.run(settings, write=True))
                path = root / first["release"]["path"]
                self.assertEqual(list(root.rglob("*.json")), [path])
                path.write_text("{}", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "immutable"):
                    witness.run(settings, write=True)
                self.assertEqual(path.read_bytes(), b"{}")
