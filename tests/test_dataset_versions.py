"""Snapshot integrity, calendar boundaries and rejection of stale derived inputs."""

import argparse
from contextlib import redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core import data_api as api
from quant_core.config import load_settings
from quant_core.datasets import daily, replicas, snapshots
from quant_core.infra.artifacts import file_reference
from quant_core.infra.cli import ExplicitArgumentParser, parse_command
from quant_core.infra.hashing import fingerprint
from quant_core.infra.parquet import parquet_new
from quant_core.infra.publication import write_object
from quant_core.schemas import SCHEMAS


def snapshot(data):
    return dict(kind=snapshots.KIND, datasets=data, sha256=fingerprint(data))


class VersionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        with patch.dict(os.environ, QUANT_DATA_ROOT=str(self.root / "warehouse_parent")):
            self.cfg = load_settings()

    def write(self, value):
        return write_object(self.cfg, self.cfg.reports / "samples", value)

    def test_empty_or_wrong_domain_never_selects_live_data(self):
        for value in [None, [], {}, False]:
            doc = snapshot({"lhb": value})
            with self.assertRaises(ValueError):
                api.read_lhb(self.cfg, symbol="000001.SZ", snapshot=doc)
        with self.assertRaises(KeyError):
            api.read_minute(
                self.cfg,
                day_from="2026-10-30",
                day_to="2026-11-02",
                snapshot=snapshot({"lhb": {"2026-10": {"path": "a"}}}),
            )

    def test_strict_day_queries_reject_phantom_days_and_changed_calendars(self):
        from quant_core.datasets import calendar, query

        day, next_day = "2026-11-27", "2026-11-28"
        observed = [day, next_day]
        check = query.coverage(day, next_day, observed, expected=[day])
        self.assertEqual(check["unexpected_days"], [next_day])
        self.assertEqual(check["coverage_status"], "partial")
        with self.assertRaisesRegex(ValueError, "日历外"):
            query.coverage(day, next_day, observed, expected=[day], strict=True)

        with patch.object(calendar, "year_calendar", return_value=[day]) as read:
            for _ in range(2):
                self.assertEqual(query.expected_days(self.cfg, day, next_day), [day])
            self.assertEqual(read.call_count, 1)
            marker = self.cfg.reports / "closing_update_v1/calendars/2026.json"
            marker.parent.mkdir(parents=True)
            marker.write_text("{}", encoding="utf-8")
            read.side_effect = lambda *_: marker.write_text("[]", encoding="utf-8") and [day]
            with self.assertRaisesRegex(ValueError, "交易日历已更新"):
                query.expected_days(self.cfg, day, next_day)
        with self.assertRaises(KeyError):
            query.expected_days(self.cfg, day, next_day, snapshot({"lhb": {"test": 1}}))

    def test_capture_refuses_changes_and_never_overwrites_other_snapshot(self):
        a, b = ({"lhb": {"2026-11": {"path": letter, "sha256": letter * 64}}} for letter in ("a", "b"))
        with (
            patch.object(snapshots, "_capture", side_effect=[a, b]),
            self.assertRaisesRegex(ValueError, "发布变更"),
        ):
            api.freeze_snapshot(self.cfg, domains=["lhb"])
        target = self.root / "saved.json"
        first = snapshot(a)
        for _ in range(2):
            api.save_snapshot(first, target)
        with self.assertRaises(ValueError):
            api.save_snapshot(snapshot(b), target)
        self.assertEqual(first, api.load_snapshot(target, sha256=first["sha256"]))
        target.write_text(json.dumps(first | dict(datasets=b)), encoding="utf8")
        with self.assertRaises(ValueError):
            api.load_snapshot(target)

    def test_daily_seam_uses_archive_only_for_matching_inputs_and_strict_calendar(self):
        oct_day, nov_day = "2026-10-30", "2026-11-02"

        def part(name, day, price):
            path = self.cfg.core / (name + ".parquet")
            data = {k: [1.0] for k in daily.OUTPUT}
            data.update(
                trade_date=[pd.Timestamp(day)],
                stock_code=["000001.SZ"],
                security_id=["id"],
                identity_warning=[False],
                close=[price],
                return_10d=[0.5],
                feature_available_at=[pd.Timestamp(day, tz="UTC")],
            )
            parquet_new(pd.DataFrame(data), path)
            return file_reference(self.cfg, path)

        original = part("oct", oct_day, 1)
        new = part("nov", nov_day, 2)
        archived = part("archive", nov_day, 2)
        history = self.write(
            dict(
                kind="market_factor_history_v1",
                months={"2026-10": dict(calendar=[oct_day], inputs=original, data=original)},
            )
        )
        release = self.write(
            dict(
                kind="closing_update_v1",
                baseline=history,
                dates=[nov_day],
                days={nov_day: dict(data=new)},
                published_at=nov_day + "T16:00:00+08:00",
                tracking_from="2026-11-01",
                as_of=nov_day,
            )
        )
        archive = dict(inputs=dict(identity=original, days={nov_day: new}), data=archived)
        pins = dict(market=history, closing=release, monthly={"2026-11": archive})

        def query(**kwargs):
            return api.read_daily(
                self.cfg, day_from=oct_day, day_to=nov_day, snapshot=snapshot({"daily": pins}), **kwargs
            )

        with self.assertRaisesRegex(ValueError, "日历依据"):
            query()
        with patch.object(daily, "closing_dates", return_value=[nov_day]):
            frame = query()
            self.assertEqual(
                frame.source_dataset.tolist(), ["market_factor_history_v1", "closing_monthly_v1"]
            )
            self.assertEqual(frame.close.tolist(), [1, 2])
            self.assertNotIn("return_10d", frame)
            self.assertEqual(query(symbols=[]).shape, (0, len(daily.OUTPUT)))
            self.assertEqual(query(symbols=[]).attrs["published_days"], [oct_day, nov_day])
            with self.assertRaises(ValueError):
                query(symbols=[" "])
            archive["inputs"]["days"][nov_day] = original
            self.assertEqual(query().source_dataset.iloc[-1], "closing_update_v1")
        empty = api.read_closing_range(
            self.cfg, day_from="2026-11-03", day_to="2026-11-04", snapshot=snapshot({"daily": pins})
        )
        self.assertEqual(list(empty), list(SCHEMAS["closing_daily"].column_map))
        self.assertEqual(empty.attrs["coverage_status"], "no_publication")
        with patch.object(daily, "closing_dates", return_value=[nov_day, "2026-11-03"]):
            with self.assertRaisesRegex(ValueError, "2026-11-03"):
                query()

    def test_liquidity_is_causal_and_invalidates_missing_days(self):
        dates = pd.bdate_range("2026-01-01", periods=65)
        panel = pd.DataFrame(
            {
                "trade_date": dates,
                "stock_code": "000001.SZ",
                "security_id": "one",
                "entry_candidate": True,
                "units_verified": True,
                "is_suspended": False,
                "identity_warning": False,
                "trade_status_native": "0",
                "is_st": False,
                "amount_cny": [10.0] * 64 + [1000.0],
            }
        )
        listing = {"one": dates[0]}
        result = daily.prepare_panel(panel, dates, listing)
        self.assertFalse(result.eligible.iloc[58])
        self.assertTrue(result.eligible.iloc[59])
        self.assertEqual(result.avg_amount_20d_cny.iloc[63], 10)
        self.assertFalse(daily.prepare_panel(panel.drop(50), dates, listing).eligible.iloc[-1])
        panel.loc[60, "is_suspended"] = True
        self.assertFalse(daily.prepare_panel(panel, dates, listing).eligible.iloc[-1])

    def test_replica_rejects_gap_changed_input_and_corruption(self):
        selected = {f"2026-11-0{i}": {"version": str(i)} for i in (2, 3, 4)}

        def source(db):
            return (
                "select trade_date::date as trade_date, '000001.SZ' as stock_code "
                "from unnest(?) days(trade_date)",
                [list(selected)],
            )

        args = (self.cfg, "opening_auction", "2026-11", replicas._auction_inputs(selected), source)
        self.assertEqual(replicas._publish(*args, expected=3)["state"], "verified")
        self.assertEqual(replicas._publish(*args)["state"], "reused")
        path = replicas.auction_replica(self.cfg, "2026-11", selected)
        self.assertTrue(path.is_file())
        gap = {k: v for k, v in selected.items() if not k.endswith("03")}
        self.assertIsNone(replicas.auction_replica(self.cfg, "2026-11", gap))
        changed = selected | {"2026-11-03": {"version": "different"}}
        self.assertIsNone(replicas.auction_replica(self.cfg, "2026-11", changed))
        path.write_bytes(b"not a valid copy")
        self.assertIsNone(replicas.auction_replica(self.cfg, "2026-11", selected))

    def test_cli_consent_is_explicit_and_not_part_of_parameters(self):
        def command(args):
            parser = argparse.ArgumentParser()
            sub = parser.add_subparsers(dest="action", required=True)
            sub.add_parser("show")
            sub.add_parser("execute")
            return parse_command(parser, argv=args, read_only=("show",))

        self.assertEqual(vars(command(["show"])), {"action": "show"})
        for args in (["--write", "execute"], ["execute", "--write"]):
            self.assertEqual(vars(command(args)), {"action": "execute"})
        for args in (["execute"], ["execute", "--wr"], ["--wr", "execute"]):
            with self.assertRaises(SystemExit) as failure, redirect_stderr(StringIO()):
                command(args)
            self.assertEqual(failure.exception.code, 2)

    def test_unproved_finance_and_source_changes_cannot_pass_a_public_read(self):
        from quant_core import financial_canonical as finance

        panel = {"sha256": "1" * 64}
        month = "2026-10"
        versions = {month: {"sha256": "2" * 64}}
        entry = dict(month=month, upstream_target_recovery=versions[month])
        release = dict(kind=finance.KIND, upstream_release=panel)
        for change in (
            {},
            {"verified_exact": False},
            {"verified_exact": "false"},
            {"verified_exact": True, "month": "2026-09"},
        ):
            with (
                self.subTest(change=change),
                patch.object(
                    finance, "latest_release", return_value=dict(release, months={month: entry | change})
                ),
                patch.object(finance, "upstream", return_value=(panel, versions)),
                self.assertRaisesRegex(ValueError, "逐值等价核验"),
            ):
                api.read_financial(self.cfg, month=month)
        with (
            patch.object(
                finance, "upstream", side_effect=[(panel, versions), ({"sha256": "3" * 64}, versions)]
            ),
            patch("quant_core.target_recovery_panel.load_month", return_value=pd.DataFrame()),
            self.assertRaisesRegex(ValueError, "读取期间"),
        ):
            api.read_financial(self.cfg, month=month, version="target_recovery_v1")

    def test_legacy_flags_are_not_abbreviated_in_child_commands(self):
        parser = ExplicitArgumentParser()
        sub = parser.add_subparsers(required=True)
        job = sub.add_parser("job")
        job.add_argument("--write", action="store_true")
        self.assertTrue(parser.parse_args(["job", "--write"]).write)
        self.assertFalse(parser.parse_args(["job"]).write)
        with self.assertRaises(SystemExit), redirect_stderr(StringIO()):
            parser.parse_args(["job", "--wr"])
