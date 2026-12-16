import contextlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from quant_core import collection_evidence as q
from quant_core.infra.artifacts import file_reference
from quant_core.infra.hashing import fingerprint
from quant_core.infra.publication import write_object
from scripts import collection_evidence as cli


class CollectionEvidenceTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.s = SimpleNamespace(warehouse=root, reports=root/"reports", data_root=root.parent)
        self.day = "2026-12-15"

    def make_post(self, n=2, accepted=1, *, official=False):
        ref = write_object(self.s, self.s.reports/"test", {"n": n})
        inputs = dict(parent=ref, receipt=ref, day="2024-06-26", requested=n, suspended=1)
        version = fingerprint(inputs)
        path = self.s.warehouse/q.PATHS["post"]/version/"manifest.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        meta = dict(version=version, inputs=inputs, files=dict(coverage=ref, post=ref),
                    official=official, accepted_rows=accepted*240, unresolved=0,
                    coverage=dict(accepted=accepted, suspended_zero_bars=1))
        path.write_text(json.dumps(meta))
        return file_reference(self.s, path)

    def test_no_writes_on_browse_and_no_implicit_publication(self):
        with patch.object(q.ths_history, "plan", side_effect=AssertionError), contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(q.status(self.s))
            self.assertFalse(self.s.reports.exists())
            for args in [["--write"], ["--boards"], ["--w", "--boards"]]:
                with self.assertRaises(SystemExit):
                    cli.main(args)
            with self.assertRaisesRegex(ValueError, "missing_collection"):
                q.publish(self.s, {})
        with self.assertRaisesRegex(ValueError, "invalid_collection"):
            q.as_ref("traded", "../" + "c"*61, "a"*64)

    def test_replay_corruption_and_previous_pin(self):
        post = self.make_post()
        first = q.publish(self.s, {"post": post})
        self.assertEqual(q.publish(self.s, {"post": post}), first)
        self.assertFalse(q._current(self.s)["research_ready"])
        for bad in [dict(post, sha256="a"*64), self.make_post(n=3), self.make_post(n=4, accepted=3, official=True)]:
            with self.assertRaises(ValueError):
                q.publish(self.s, {"post": bad})
            self.assertEqual(q.status(self.s), first)
        second = q.publish(self.s, {"post": self.make_post(n=5, accepted=4)})
        self.assertNotEqual(first, second)
        self.assertEqual(q._current(self.s)["previous"], first["manifest"])
        (self.s.warehouse/second["manifest"]["path"]).write_text("{}")
        with self.assertRaises(ValueError):
            q.status(self.s)

    def test_board_requires_stable_catalogue_and_keeps_existing_pins(self):
        original = q.publish(self.s, {"post": self.make_post()})
        receipt = dict(status="checkpoint", day=self.day, receipt={"id": 3})
        plan = dict(admission=dict(ready=True), progress={"a": {"start": "2020-01-01"}}, day=self.day, latest=receipt)
        with (patch.object(q.ths_index_store, "_refs", side_effect=[["a"], ["b"], ["b"], ["b"]]),
              patch.object(q.ths_history, "latest", return_value=receipt),
              patch.object(q.ths_history, "plan", return_value=plan)):
            with self.assertRaisesRegex(ValueError, "snapshot_changed"):
                q.publish(self.s, {}, boards=True)
            self.assertEqual(q.status(self.s), original)
            second = q.publish(self.s, {}, boards=True)
            self.assertEqual(second["items"], original["items"])
            self.assertEqual(second["boards"]["catalogue"], fingerprint(["b"]))
            receipt["status"] = "running"
            with self.assertRaisesRegex(ValueError, "not_final"):
                q.publish(self.s, {}, boards=True)

    def test_daily_only_resolution_needs_original_keys_and_proof(self):
        from quant_core import minute_resolution as module

        reader = q.PublicationReader(self.s)
        folder = self.s.reports/"test"
        base = dict(version="v", start=self.day, through=self.day, registered_days=1,
                    summary=dict(security_days=20, affected=1))
        parent = write_object(self.s, folder, base)
        row = dict(category="other_gap", level="separate_minute_gap", day=self.day, stock_code="a",
                   research_ready=False, minute_status="unchanged")
        proof = dict(rows=[row], version="digest", research_ready=False)
        ref = write_object(self.s, folder, proof)
        obj = base | dict(inputs=dict(traded_manifest=parent, crosscheck_receipt=parent),
                          source_version="v", version="digest", evidence=ref,
                          summary=module._summarize([row], 20), daily_evidence_scope="plain_only",
                          registered_only=True, research_ready=False, replaces_minutes=False,
                          complete_external_evidence=True)
        self.assertEqual(q._resolution(reader, obj)["historical_gap"], 1)
        for changes in (dict(evidence=write_object(self.s, folder, proof | dict(rows=[row, row]))),
                        dict(replaces_minutes=True), dict(complete_external_evidence=False),
                        dict(summary=obj["summary"] | dict(historical_gap=0))):
            with self.assertRaisesRegex(ValueError, "invalid_minute_resolution"):
                q._resolution(reader, obj | changes)

    def test_rejects_executable_labels_and_false_minute_totals(self):
        reader = q.PublicationReader(self.s)
        ref = write_object(self.s, self.s.reports/"test", {"through": self.day})
        doc = dict(through=self.day, inputs=dict(conflict_report=ref), research_ready=False,
                   replaces_minutes=False, registered_only=True, data=ref, summary=dict(aggregated=3,
                   quarantined=1, affected=4, categories={"a": 3}, security_days=8))
        with self.assertRaisesRegex(ValueError, "invalid_traded"):
            q._traded(reader, doc)
        obj = dict(data=ref, research_ready=False, evaluation_only=False,
                   audit=dict(all_horizon_observations={}))
        with self.assertRaisesRegex(ValueError, "invalid_label"):
            q._labels(reader, obj)
