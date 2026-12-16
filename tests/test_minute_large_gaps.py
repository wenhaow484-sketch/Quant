"""Local synthetic historical price checks. No credentials, history access or transfers."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from quant_core import minute_large_gaps as job
from quant_core.infra.hashing import fingerprint
from quant_core.infra.publication import PublicationReader, write_object

source = job.source


class LargeGaps(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.s = SimpleNamespace(
            warehouse=root, reports=root / "reports", state=root / "state", raw=root / "raw"
        )
        self.r = PublicationReader(self.s)

    def test_unmodified_amount_gap_and_rounding(self):
        one = source._bar(dict(volume=100, amount=10100, low=101.01, high=103))
        two = source._bar(dict(volume=100, amount=10400.01, low=101.01, high=103))
        self.assertEqual((one["delta_fen"], two["delta_fen"]), (-100, 10001))
        for edit in (dict(amount=1.001), dict(volume=0), dict(volume=0.5), dict(high=1)):
            with self.assertRaises(ValueError):
                source._bar(dict(volume=100, amount=10100, low=101.01, high=103) | edit)

    def test_zero_display_and_lunch_do_not_justify_trades(self):
        grid = source.opening.session("2026-01-05")
        target = source._bar(dict(volume=100, amount=100, low=2, high=2))
        empty = source._bar(dict(volume=0, amount=0, low=1, high=1))
        earlier = source._bar(dict(volume=100, amount=100, low=1, high=1))
        self.assertIsNone(empty["delta_fen"])
        for first, idx, active, continuous in (
            (empty, 50, False, False),
            (earlier, 120, True, False),
            (earlier, 50, True, True),
        ):
            self.assertEqual(
                source._enclosures([first, target, target], grid, idx),
                dict(in_display=True, in_three=active, in_continuous=continuous),
            )

    def test_compare_keeps_external_mismatch_and_timestamp(self):
        bar = source._bar(dict(volume=1000000, amount=1000000, low=2, high=2))
        item = dict(index=1, window=[bar] * 3, day="2026-01-05", label="09:32:00")
        data = dict(
            time=["", "2026-01-05 09:32", ""],
            table={
                k: [v] * 3
                for k, v in dict(open=3, high=3, low=2, close=3, volume=1000000, amount=4000000).items()
            },
        )
        out = source.compare(item, data)
        self.assertTrue(out["million"] and out["volume_equal"] and out["active"])
        self.assertFalse(out["range_equal"] or out["same_side"])
        self.assertEqual(out["amount_difference_fen"], -300000000)
        with self.assertRaises(ValueError):
            source.compare(item | dict(label="09:31:00"), data)

    def test_meter_enforces_call_and_charge_bounds(self):
        task = source.hf.task("2026-01-05", ["000001.SZ"])
        plan = dict(selected=[task], upper=job.requests.controls._cost([[task]]))
        obs = dict(
            calls=1,
            quota_checks=1,
            unknown_billing_calls=0,
            upper_bound_exceeded=False,
            http_calls=3,
            charged_or_reserved=dict(market=1440, basic=0),
        )
        fresh = [dict(charged=1440)]
        self.assertTrue(job._meter(plan, fresh, obs))
        for edit in (
            dict(quota_checks=0),
            dict(unknown_billing_calls=1),
            dict(http_calls=5),
            dict(charged_or_reserved=dict(market=1439)),
            dict(upper_bound_exceeded=True),
        ):
            self.assertFalse(job._meter(plan, fresh, obs | edit))
        self.assertFalse(
            job._meter(plan, [dict(charged=1441)], obs | dict(charged_or_reserved=dict(market=1441)))
        )

    def test_pilot_only_and_skip_overlap(self):
        first = source.hf.task("2026-01-05", ["000001.SZ"])
        second = source.hf.task("2025-12-31", ["000002.SZ"])
        data = dict(reader=self.r, batches=[[first], [second]], inputs={})
        with (
            patch.object(job.ths_history, "admission", return_value=dict(ready=True, day="2026-01-05")),
            patch.object(job.ths_history, "_reserves", return_value={}),
            patch.object(job.requests, "update_due", return_value=False),
        ):
            self.assertEqual(job._plan(self.s, data)[0]["selected"], [first])
            self.assertEqual(job._selection([first, second], 1), [second])
            similar = source.hf.task("2025-12-31", ["000001.SZ", "000002.SZ"])
            target = job.requests.folder(self.s, similar) / "attempt.json"
            target.parent.mkdir(parents=True)
            job.requests.json_new(target, dict(task=similar))
            self.assertEqual(job._plan(self.s, data)[0]["blocked_by"], "overlapping_review_request")

    def test_unresolved_marker_cannot_issue_or_retry(self):
        task = source.hf.task("2026-01-05", ["000001.SZ"])
        job.requests.folder(self.s, task).mkdir(parents=True)
        with patch.object(job.ths_history, "admission", return_value=dict(ready=False, day=None)):
            plan, _ = job._plan(self.s, dict(reader=self.r, batches=[[task]], inputs={}))
        self.assertFalse(plan["selected"])
        self.assertEqual(plan["blocked_by"], "uncertain_previous_attempt")

    def test_no_consent_or_stale_digest_never_starts_collection(self):
        for kw in (dict(write=True), dict(plan_sha256="a" * 64), dict(write=True, plan_sha256="b" * 63)):
            with self.assertRaises(ValueError):
                job.run(self.s, **kw)
        with (
            patch.object(job, "_data", return_value={}),
            patch.object(job, "_plan", return_value=(dict(blocked_by=None), {})),
            patch.object(job.requests, "collect") as collect,
        ):
            self.assertEqual(job.run(self.s, write=True, plan_sha256="a" * 64)["status"], "blocked")
            collect.assert_not_called()

    def test_no_replay_if_claimed_execution_or_mismatched_rows(self):
        task = source.hf.task("2026-01-05", ["000001.SZ"])
        link = dict(charged=1440)
        plan = dict(
            input_hash=fingerprint({}),
            blocked_by=None,
            links=[link],
            selected=[],
            upper=job.requests.controls._cost([]),
        )
        data = dict(reader=self.r, batches=[[task]], inputs={}, rows=[])
        result = dict(rows=[dict(external=dict(active=True, volume_equal=True))], summary=dict(external=1))
        obj = dict(
            inputs={},
            plan=plan,
            plan_sha256=fingerprint(plan),
            links=[link],
            status="processed",
            reason=None,
            actual=None,
            **result,
            **source.FLAGS,
        )

        def check(doc):
            return job.verify(self.s, write_object(self.s, self.s.reports / job.FOLDER, doc)["sha256"])

        with (
            patch.object(job, "_data", return_value=data),
            patch.object(job.requests, "inventory", return_value=([link], {}, [], None)),
            patch.object(source, "audit", return_value=result),
            patch.object(job, "_check"),
        ):
            self.assertEqual(check(obj)["status"], "verified")
            edit: dict
            for edit in (
                dict(executable=True),
                dict(shifts_applied=True),
                dict(rows=[]),
                dict(admitted=False),
                dict(summary=dict(external=0)),
                dict(plan_sha256="a" * 64),
            ):
                with self.assertRaises(ValueError):
                    check(obj | edit)
