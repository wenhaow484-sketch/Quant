import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from quant_core import ths_index_members as members
from quant_core import ths_index_store as store


DAY = "2026-12-02"
CODE = "886040.TI"
STAMP = "2026-12-02T12:45:00+00:00"


def member_report(kind="index", codes=("600000.SH", "920001.BJ")):
    report = members.REPORTS[kind]
    columns = [[DAY] * len(codes), list(codes), ["样本"] * len(codes)]
    if kind == "block":
        columns.append(["概念"] * len(codes))
    return {"errorcode": 0, "dataVol": len(columns) * len(codes),
            "tables": [{"table": {f"{report}_f00{i}": values for i, values in enumerate(columns, 1)}}]}


def breadth_report(values, code=CODE):
    return {"errorcode": 0, "dataVol": 3, "tables": [{"thscode": code, "time": [DAY],
            "table": {field: [n] for field, n in zip(members.COUNTS.values(), values, strict=True)}}]}


class TestMemberReports(unittest.TestCase):
    def test_request_identities_and_observation_time(self):
        index = members.member_request(CODE, DAY)
        block = members.member_request(CODE, DAY, "block", "001042_309059")
        self.assertEqual(index["functionpara"]["iv_zsdm"], CODE)
        self.assertEqual(block["functionpara"]["blockname"], "001042_309059")
        with self.assertRaises(ValueError):
            members.member_request(CODE, DAY, "block")
        for kind in members.REPORTS:
            data = member_report(kind)
            rows = members.parse_members(data, CODE, DAY, kind, STAMP, "receipt")
            self.assertEqual([r["domestic_a"] for r in rows], [True, False])
            self.assertEqual({r["evidence_kind"] for r in rows}, {"observed_after_close"})
            rows = members.parse_members(data, CODE, DAY, kind, "2026-12-02T16:01:00+00:00", "r")
            self.assertEqual({r["evidence_kind"] for r in rows}, {"historical_lookup"})

    def test_incomplete_responses_and_wrong_date(self):
        bad = member_report()
        bad["dataVol"] -= 1
        for payload, day in ((bad, DAY), (member_report(), "2026-12-01"),
                             (member_report(codes=("600001.SH", "600001.SH")), DAY)):
            with self.assertRaises(ValueError):
                members.parse_members(payload, CODE, day, "index", STAMP, "r")

    def test_zero_missing_and_inconsistent_breadth(self):
        target = {(CODE, DAY), ("886058.TI", DAY)}
        rows = members.parse_breadth(breadth_report([0, 3, 0]), target, STAMP, "r")
        self.assertEqual(rows[0]["limit_up_count"], 0)
        self.assertEqual([r["status"] for r in rows], ["verified", "source_gap"])
        self.assertIsNone(rows[1]["limit_up_count"])
        rows = members.parse_breadth(breadth_report([3, None, 1]), target, STAMP, "r")
        self.assertEqual(rows[0]["status"], "source_gap")
        rows = members.parse_breadth(breadth_report([0, 1, 2]), target, STAMP, "r")
        self.assertEqual(rows[0]["status"], "inconsistent_counts")
        with self.assertRaises(ValueError):
            members.parse_breadth(breadth_report([-1, 1, 0]), target, STAMP, "r")


class TestPublishedMembers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.settings = SimpleNamespace(warehouse=root, state=root / "state", core=root / "core", raw=root / "raw")
        self.directory(DAY, CODE, 2)

    def directory(self, day, code, priority, group="concept", end=None):
        row = dict(trade_date=day, index_code=code, name="MLOps概念", group=group, block_code="001042_309059",
                   priority=priority, start_date="2013-01-04", end_date=end, scope="test")
        receipt = store.save_raw(self.settings, "directory", {}, {}, day)
        store.save_partition(self.settings, "directory", day, receipt, [row], store.DIRECTORY_COLUMNS)

    def test_retired_and_renamed_directory_priority_kept(self):
        self.directory("2026-12-03", CODE, None, end="2026-12-03")
        self.directory("2026-12-04", "883404.TI", None, "wind")
        catalog = members._catalog(self.settings, True)
        self.assertEqual(catalog[CODE]["priority"], 2)
        self.assertFalse(members._active(catalog[CODE], "2026-12-03"))
        self.assertNotIn("883404.TI", members._catalog(self.settings, False))

    def test_member_resume_and_independent_block_gap(self):
        with patch.object(members, "_range", return_value=[DAY]), patch.object(
                members, "_overnight_reserve", return_value=0), patch.object(
                members, "_call", side_effect=[member_report(), {"errorcode": -4001}]) as call:
            run = lambda kind: members.run_members(self.settings, None, DAY, DAY, kind=kind)
            self.assertEqual(run("index")["published"], 1)
            self.assertEqual(run("index")["calls"], 0)
            self.assertEqual(run("block")["status"], "source_gaps")
            self.assertEqual(run("block")["calls"], 0)
            self.assertEqual(call.call_count, 2)
        self.assertEqual(len(members.read_members(self.settings, DAY, CODE)), 2)
        self.assertEqual(members.read_members(self.settings, DAY, CODE, kind="block"), [])
        stats = members.coverage_status(self.settings, DAY)
        self.assertEqual(stats["index_members"]["observed"], 1)
        self.assertIsNone(stats["index_members"]["latest_priority_complete"])
        self.assertEqual(stats["block_members"]["observed"], 0)
        self.assertEqual(stats["block_members"]["latest_observed"], DAY)

    def test_recheck_only_skips_new_keys_and_already_queried_gaps(self):
        second = breadth_report([None, 1, 0])
        second["tables"][0].pop("time")
        with patch.object(members, "_range", return_value=[DAY]), patch.object(
                members, "_overnight_reserve", return_value=0), patch.object(
                members, "_call", side_effect=[breadth_report([None, 1, 0]), second]) as call:
            def run(check=True):
                return members.run_breadth(self.settings, None, DAY, DAY, recheck_only=check)
            self.assertEqual(run()["calls"], 0)
            self.assertEqual(run(False)["calls"], 1)
            self.assertEqual(run()["calls"], 1)
            self.assertEqual(run()["calls"], 0)
            self.assertEqual([c.args[3] for c in call.call_args_list], ["date_sequence", "basic_data_service"])
            self.assertEqual(members.read_breadth(self.settings, DAY)[0]["status"], "rechecked_source_gap")
            with self.assertRaises(ValueError):
                members.run_breadth(self.settings, None, DAY, DAY, retry_gaps=True, recheck_only=True)

    def test_breadth_retry_and_idempotent_publication(self):
        correction = breadth_report([17, 1, 1])
        correction["tables"][0].pop("time")
        with patch.object(members, "_range", return_value=[DAY]), patch.object(
                members, "_overnight_reserve", return_value=0), patch.object(
                members, "_call", side_effect=[breadth_report([None, 1, 0]), correction]) as call:
            def run(retry=False):
                return members.run_breadth(self.settings, None, DAY, DAY, retry_gaps=retry)
            self.assertEqual(run()["status"], "source_gaps")
            self.assertEqual(run()["calls"], 0)
            self.assertEqual(run(True)["published"], 1)
            self.assertEqual(run(True)["calls"], 0)
            self.assertEqual(call.call_count, 2)
            self.assertEqual([c.args[3] for c in call.call_args_list], ["date_sequence", "basic_data_service"])
        rows = members.read_breadth(self.settings, DAY)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["up_count"], rows[0]["limit_up_count"]), (17, 1))
        self.assertEqual(members.coverage_status(self.settings, DAY)["breadth"]["observed"], 1)

    def test_old_history_requires_verified_modern_coverage(self):
        with patch.object(members, "_range", return_value=["2019-12-31"]), patch.object(
                members, "_overnight_reserve", return_value=0), patch.object(
                members, "_older_eligible", return_value=set()), patch.object(members, "_call") as charge:
            for run in (members.run_breadth, members.run_members):
                self.assertEqual(run(self.settings, None, "2019-12-31", "2019-12-31")["status"],
                                 "modern_coverage_required")
            charge.assert_not_called()

    def test_both_lists_share_one_batch_limit_and_resume_separately(self):
        with patch.object(members, "_range", return_value=[DAY]), patch.object(
                members, "_overnight_reserve", return_value=12), patch.object(
                members, "_call", side_effect=[member_report(), member_report("block")]) as charge:
            first = members.run_members(self.settings, None, DAY, DAY, kind="both", max_calls=1)
            self.assertEqual((first["status"], first["next_kind"]), ("batch_limit", "block"))
            second = members.run_members(self.settings, None, DAY, DAY, kind="both", max_calls=1)
            self.assertEqual((second["status"], second["published"]), ("complete", 1))
            self.assertEqual([c.args[-1] for c in charge.call_args_list], [12, 12])
