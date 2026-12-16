"""Synthetic independent checks for the new dates. No network or warehouse access."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from quant_core import minute_history_extremes as job
from quant_core.infra.hashing import fingerprint
from quant_core.infra.publication import PublicationReader, write_object


class HistoryExtremes(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.s = SimpleNamespace(
            warehouse=root, reports=root / "reports", state=root / "state", raw=root / "raw"
        )
        self.r = PublicationReader(self.s)
        self.rows: list[dict] = []
        self.batches: list[list[dict]] = []
        self.known: dict[str, dict] = {}
        for i, (day, code, when) in enumerate(job.CASES):
            self.assertEqual(when, "13:01:00")
            task = job.source.hf.task(day, [code])
            self.batches.append([task])
            normal = dict(open=2, low=2, high=2, close=2, amount=2000000, volume=1000000)
            quote = normal | dict(amount=1000000 if not i else 3000000)
            target = job.source._bar(quote)
            other = job.source._bar(normal | dict(low=1, high=3))
            window = [other, target, target]
            checks = job.source._enclosures(window, job.source.opening.session(day), 120)
            self.rows.append(
                dict(
                    day=day,
                    code=code,
                    label=when,
                    index=1,
                    window=window,
                    in_daily=True,
                    daily_volume_equal=True,
                    post_amount_equal=True,
                    post_trades_equal=True,
                    **checks,
                )
            )
            ext = dict(time=["", day + " 13:01", ""], table={k: [v] * 3 for k, v in quote.items()})
            self.known[fingerprint(task)] = dict(values={code: ext}, receipt="synthetic")
        self.data = dict(
            reader=self.r,
            rows=self.rows,
            batches=self.batches,
            inputs=dict(rules=job._rules(), rows=fingerprint(self.rows)),
        )
        self.obs = dict(
            calls=1,
            quota_checks=1,
            http_calls=4,
            charged_or_reserved=dict(market=1440),
            unknown_billing_calls=0,
            upper_bound_exceeded=False,
        )
        self.collect = self.enterContext(patch.object(job.REQUESTS, "collect", return_value=(None, self.obs)))
        self.enterContext(patch.object(job, "_data", return_value=self.data))

    def plan(self, links):
        group = self.batches[len(links) : len(links) + 1]
        return dict(
            input_hash=fingerprint(self.data["inputs"]),
            selected=group[0] if group else [],
            links=links,
            upper=job.REQUESTS.controls._cost(group),
            blocked_by=None,
        )

    def publish(self, links, edit=None):
        plan = self.plan(links)
        marker = write_object(self.s, self.s.reports / "mock", dict(plan_sha256=fingerprint(plan)))
        updated = links + [dict(charged=1440, attempt=marker)]
        n = len(updated)
        confirmed = dict(list(self.known.items())[:n])
        inventory = (updated, confirmed, self.batches[n:], None)
        if edit:
            edit(inventory)
        with (
            patch.object(job.previous, "_plan", return_value=(plan, {})),
            patch.object(job.REQUESTS, "inventory", return_value=inventory),
        ):
            result = job.run(self.s, write=True, plan_sha256=fingerprint(plan))
            if result["status"] != "blocked":
                self.assertEqual(job.verify(self.s, result["receipt"]["sha256"]), result)
        return result, inventory

    def test_both_directions_lunch_retains_source(self):
        result = job.source.audit(self.rows, self.batches, self.known)
        summary = result["summary"]
        self.assertEqual((summary["in_three"], summary["in_continuous"], summary["million"]), (2, 0, 2))
        self.assertEqual(
            [r["external"]["window"][1]["delta_fen"] for r in result["rows"]], [-100000000, 100000000]
        )
        self.assertFalse(summary["shifts_applied"] or summary["research_ready"] or summary["admitted"])
        first = next(iter(self.known.values()))
        first["values"][self.rows[0]["code"]]["table"].pop("volume")
        with self.assertRaises(KeyError):
            job.source.audit(self.rows, self.batches, self.known)

    def test_explicit_mode_and_one_sealed_day(self):
        bad_modes: list[dict] = [
            dict(write=1),
            dict(write="true"),
            dict(write=True),
            dict(plan_sha256="a" * 64),
            dict(write=True, plan_sha256=123),
            dict(write=True, plan_sha256="a" * 63),
        ]
        for opts in bad_modes:
            with self.assertRaisesRegex(ValueError, "mode"):
                job.run(self.s, **opts)
        for override in [
            dict(blocked_by="external_request_overlap"),
            dict(selected=self.batches[1]),
            dict(upper=job.REQUESTS.controls._cost(self.batches)),
            dict(selected=[x[0] for x in self.batches]),
        ]:
            plan = self.plan([]) | override
            with patch.object(job.previous, "_plan", return_value=(plan, {})):
                self.assertIn(job.run(self.s)["status"], ("blocked", "planned"))
                for digest in (fingerprint(plan), "0" * 64):
                    with self.assertRaises(ValueError):
                        job.run(self.s, write=True, plan_sha256=digest)
        self.collect.assert_not_called()

    def test_checkpoint_then_replay_and_no_resend(self):
        first, inv = self.publish([])
        last, final = self.publish(inv[0])
        self.assertEqual([first["status"], last["status"]], ["checkpoint", "processed"])
        self.assertEqual(last["summary"]["external"], 2)
        self.assertEqual([call.args[2]["selected"] for call in self.collect.call_args_list], self.batches)
        plan = self.plan(final[0])
        with patch.object(job.previous, "_plan", return_value=(plan, self.known)):
            done = job.run(self.s, write=True, plan_sha256=fingerprint(plan))
            self.assertEqual(done["status"], "already_collected")
        self.assertEqual(self.collect.call_count, 2)
        with patch.object(job.REQUESTS, "inventory", return_value=inv):
            self.assertEqual(job.verify(self.s, first["receipt"]["sha256"]), first)
        original = self.r.json(last["receipt"])
        with patch.object(job.REQUESTS, "inventory", return_value=final):
            for bad in [
                dict(status="checkpoint"),
                dict(actual=self.obs | dict(calls=2)),
                dict(admitted=False),
                dict(replaces_minutes=True),
                dict(rows=[]),
                dict(summary={}),
            ]:
                altered = write_object(self.s, self.s.reports / job.FOLDER, original | bad)
                with self.assertRaisesRegex(ValueError, "replay"):
                    job.verify(self.s, altered["sha256"])

    def test_disputed_first_or_unknown_billing_stops(self):
        def mismatch(inv):
            case = self.rows[0]
            next(iter(inv[1].values()))["values"][case["code"]]["table"]["volume"][1] = 1

        result, _ = self.publish([], mismatch)
        self.assertEqual(result["reason"], "pilot_incomparable")
        self.obs["unknown_billing_calls"] = 1
        result, _ = self.publish([])
        self.assertEqual(result["reason"], "quota_unconfirmed")

    def test_unregistered_ledger_cannot_expand_scope(self):
        db, reader = MagicMock(), MagicMock()
        reader.json.side_effect = [dict(source=dict(day=i), stats={}, data={}) for i in range(122)]
        days = [dict(day=i, amounts=dict(receipt={}, stats={})) for i in range(122)]
        parent = dict(inputs=dict(days=days), info=dict(days=122))
        db.execute.return_value.fetchall.return_value = [("2020-01-01", "000001.SZ", "13:01:00")]
        with self.assertRaisesRegex(ValueError, "unexpected_cases"):
            job._cases(db, reader, parent)
        self.collect.assert_not_called()
