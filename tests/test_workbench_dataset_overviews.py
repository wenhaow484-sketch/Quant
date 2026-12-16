import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import duckdb

from quant_core import workbench_dataset_overviews as profiles
from quant_core.config import Settings


def _ref(file, root):
    return dict(path=file.relative_to(root).as_posix(), sha256=hashlib.sha256(file.read_bytes()).hexdigest())


class DatasetOverviewTests(unittest.TestCase):
    def test_daily_counts_actual_close_union_and_refreshes_only_replaced_partitions(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            s = Settings(root / "settings", root, root, root / "raw", root / "core",
                         root / "mart", root / "state", root / "reports", root / "catalog", "")
            s.core.mkdir()
            with duckdb.connect() as db:
                def partition(name, rows):
                    path = s.core / (name + ".parquet")
                    db.execute("CREATE OR REPLACE TEMP TABLE prices(trade_date DATE, close DOUBLE)")
                    db.executemany("INSERT INTO prices VALUES (?, ?)", rows)
                    db.execute("COPY prices TO ? (FORMAT PARQUET)", [str(path)])
                    manifest = s.core / (name + ".json")
                    manifest.write_text(json.dumps({"research_ready": False, "files": [
                        {"table": "daily_prices", **_ref(path, s.core)}]}), encoding="utf-8")
                    return {"source": {"base_core": {"root": "core", "manifest": _ref(manifest, s.warehouse)}}}

                old = partition("before", [("2024-11-04", 1.0), ("2024-11-05", None)])
                new = partition("after", [("2024-11-04", 1.0), ("2024-11-05", 2.0)])

            hist = {"months": {"2024-11": old}}
            inc = {"days": {}}

            def publish_day(day, n, missing):
                inc["days"][day] = {"summary": {"trade_date": day, "securities": n, "missing_counts": {"close": missing}}}

            publish_day("2024-11-04", 1, 0)
            publish_day("2024-12-02", 3, 3)
            with patch.object(profiles.market_factor_store, "current_market", return_value=(None, hist)), \
                    patch.object(profiles.closing_update, "latest", return_value=inc), \
                    patch.object(profiles, "selected_views", wraps=profiles.selected_views) as scan:
                first = profiles.dataset_overview(s, "daily")
                self.assertEqual(first["scope"], "2024-11-04 至 2024-11-04")
                self.assertEqual(first["facts"][0]["value"], "1 天")
                publish_day("2024-12-03", 4, 1)
                next_day = profiles.dataset_overview(s, "daily")
                self.assertEqual(next_day["facts"][0]["value"], "2 天")
                self.assertEqual(next_day["scope"], "2024-11-04 至 2024-12-03")
                self.assertEqual(scan.call_count, 1)
                hist["months"]["2024-11"] = new
                self.assertEqual(profiles.dataset_overview(s, "daily")["facts"][0]["value"], "3 天")
                self.assertEqual(scan.call_count, 2)

    def test_minute_uses_only_plain_rows_and_can_report_missing_historical_counts(self):
        parts = [{"day": "2024-03-04", "statistics": {"plain": {"rows": 240}, "post": {"rows": 200}}},
                 {"day": "2024-03-06", "statistics": {"plain": {"rows": 400}, "post": {"rows": 350}}}]
        with patch.object(profiles.minute_catalog, "partitions", return_value=parts):
            self.assertEqual(profiles.dataset_overview(None, "minute_bars")["facts"][1]["value"], "640 根")
            del parts[1]["statistics"]["plain"]["rows"]
            profile = profiles.dataset_overview(None, "minute_bars")
            self.assertEqual([f["value"] for f in profile["facts"]], ["2 天"])
            parts.append(parts[0])
            self.assertFalse(profiles.dataset_overview(None, "minute_bars")["facts"])

    def test_auction_acceptance_explicitly_ends_before_newly_published_date(self):
        release = {"2024-03-04": {}, "2024-03-05": {}}
        audit = dict(first="2024-03-04", last="2024-03-04", usable=50, suspended=5, pending=2)
        with patch.object(profiles.opening_auction, "releases", return_value=release), \
                patch.object(profiles, "auction_accepted_quality", return_value=audit):
            profile = profiles.dataset_overview(None, "opening_auction")
        self.assertEqual(profile["scope"], "2024-03-04 至 2024-03-05")
        self.assertIn("2024-03-04 至 2024-03-04", profile["note"])
        self.assertIn("待核 2", profile["note"])
        with patch.object(profiles.opening_auction, "releases", return_value=release), \
                patch.object(profiles, "auction_accepted_quality", side_effect=ValueError("invalid release")):
            partial = profiles.dataset_overview(None, "opening_auction")
        self.assertEqual([fact["value"] for fact in partial["facts"]], ["2 天"])
        self.assertIn("待核", partial["note"])

    def test_lhb_proves_seat_details_only_when_placeholder_count_exists(self):
        info = dict(first="2024-03-04", last="2024-03-05", sessions=2, events=9, seats=100, placeholders=12)
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "domain.db"
            db.touch()
            with patch.object(profiles.lhb_catalog, "db_path", return_value=db), \
                    patch.object(profiles.lhb_catalog, "status", return_value=info):
                self.assertEqual(profiles.dataset_overview(None, "lhb")["facts"][-1]["value"], "88 条")
                del info["placeholders"]
                self.assertEqual(len(profiles.dataset_overview(None, "lhb")["facts"]), 2)

    def test_finance_separates_earlier_inputs_and_latest_signal_months(self):
        target = {"panel": "manifest", "published": True, "version": "selected"}
        anchor = {"sha256": "early"}
        with TemporaryDirectory() as tmp:
            config = Path(tmp) / "config"
            config.mkdir()
            (config / "target_recovery_release_v1.json").write_text(json.dumps(target), encoding="utf-8")
            (config / "early_financial_release_v2.json").write_text(json.dumps(anchor), encoding="utf-8")
            with patch.object(profiles, "PROJECT_ROOT", Path(tmp)), patch.object(profiles, "PublicationReader") as reader, \
                    patch.object(profiles.financial_canonical, "latest_release", return_value=None), \
                    patch.object(profiles.early_financial_live, "current",
                                 return_value=({"months": {"2019-02": "path"}}, {}, anchor)):
                reader.return_value.json.side_effect = [
                    {"outputs": {"months": "pinned index"}}, {"2024-01": {}, "2024-02": {}}]
                result = profiles.dataset_overview(None, "finance")
        self.assertEqual(result["scope"], "2024-01 至 2024-02（特征信号月）")
        self.assertEqual([x["value"] for x in result["facts"]], ["2 个月", "1 个月", "selected"])
        self.assertIn("2019-02", result["note"])

    def test_legacy_finance_selection_and_no_silent_fallback_for_broken_published_evidence(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config"
            config.mkdir()
            s = Settings(root / "settings", root, root, root / "raw", root / "core",
                         root / "mart", root / "state", root / "reports", root / "catalog", "")
            panel = root / "panel.json"
            panel.write_text(json.dumps({"months": {"2021-01": {}, "2021-02": {}}}), encoding="utf-8")
            v8 = config / "ml_disclosure_release_v8.json"
            v8.write_text(json.dumps({"version": "ml_disclosure_recovery_v8", "panel": _ref(panel, root)}))
            v9 = config / "ml_complete_release_v9.json"
            target = config / "target_recovery_release_v1.json"
            with patch.object(profiles, "PROJECT_ROOT", root):
                v8_card = profiles.dataset_overview(s, "finance")
                self.assertEqual(v8_card["facts"][-1]["value"], "ml_disclosure_recovery_v8")
                v9.write_text(json.dumps({"published": False}), encoding="utf-8")
                target.write_text(json.dumps({"published": False}), encoding="utf-8")
                self.assertEqual(profiles.dataset_overview(s, "finance"), v8_card)
                v9.write_text(json.dumps({"published": True, "version": "ml_complete_v9", "panel": _ref(panel, root)}))
                self.assertEqual(profiles.dataset_overview(s, "finance")["facts"][-1]["value"], "ml_complete_v9")
                target.write_text(json.dumps({"published": True, "version": "target_recovery_v1",
                                              "panel": dict(_ref(panel, root), sha256="0"*64)}))
                self.assertEqual(profiles.dataset_overview(s, "finance")["facts"], [])

    def test_canonical_months_augment_matching_recovery_and_standalone_uses_only_materialized_months(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config"
            config.mkdir()
            s = Settings(root / "settings", root, root, root / "raw", root / "core",
                         root / "mart", root / "state", root / "reports", root / "catalog", "")
            upstream_months = {"2024-01": {"path": "jan", "sha256": "0"*64},
                               "2024-02": {"path": "feb", "sha256": "1"*64}}
            index = root / "months.json"
            index.write_text(json.dumps(upstream_months))
            upstream = root / "panel.json"
            upstream.write_text(json.dumps({"outputs": {"months": _ref(index, root)}}))
            target = config / "target_recovery_release_v1.json"
            target.write_text(json.dumps({"version": "target_recovery_v1", "published": True, "panel": _ref(upstream, root)}))
            canonical = {"kind": profiles.financial_canonical.KIND, "upstream_release": _ref(upstream, root),
                         "months": {"2024-01": {"month": "2024-01", "verified_exact": True,
                                                 "upstream_target_recovery": upstream_months["2024-01"]}}}
            with patch.object(profiles, "PROJECT_ROOT", root), \
                    patch.object(profiles.financial_canonical, "latest_release", return_value=canonical):
                full = profiles.dataset_overview(s, "finance")
                self.assertEqual(full["facts"][0]["value"], "2 个月")
                self.assertIn("1 个信号月已单层物化", full["note"])
                target.unlink()
                alone = profiles.dataset_overview(s, "finance")
                self.assertEqual(alone["facts"][0]["value"], "1 个月")
                self.assertEqual(alone["facts"][1]["value"], profiles.financial_canonical.KIND)
                canonical["months"]["2024-01"]["upstream_target_recovery"] = upstream_months["2024-02"]
                self.assertFalse(profiles.dataset_overview(s, "finance")["facts"])
