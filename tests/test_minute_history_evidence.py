"""A frozen support report may not expand the review or silently transfer a trade."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from quant_core import minute_history_evidence as support
from quant_core.infra.publication import PublicationReader, write_object


class HistoryEvidence(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.settings = SimpleNamespace(warehouse=root, reports=root / "reports", state=root / "state")
        self.reader = PublicationReader(self.settings)
        self.snapshot = dict(inputs=support._pins(), totals=dict(days=1), pairs=[], **support.FLAGS)

    def test_explicit_publish_and_deterministic_replay(self):
        with patch.object(support, "_build", return_value=self.snapshot):
            plan = support.run(self.settings)
            for kw in (
                dict(write=1),
                dict(write=True),
                dict(write=True, version="0" * 64),
                dict(version=plan["version"]),
                dict(receipt="../invalid"),
                dict(write=True, version=plan["version"], receipt="a" * 64),
            ):
                with self.assertRaises(ValueError):
                    support.run(self.settings, **kw)
            self.assertFalse(self.settings.reports.exists())
            first = support.run(self.settings, write=True, version=plan["version"])
            replay = support.run(self.settings, receipt=first["receipt"]["sha256"])
            self.assertEqual(first, replay | dict(status="published"))
            self.assertFalse(replay["research_ready"] or replay["admitted"] or replay["shifts_applied"])
            self.assertEqual(len(list(self.settings.reports.rglob("*.json"))), 1)
            with patch.object(support, "_build", return_value=self.snapshot | dict(pairs=[{}])):
                with self.assertRaisesRegex(ValueError, "readback"):
                    support.run(self.settings, receipt=first["receipt"]["sha256"])

    def test_missing_or_altered_support_fails_closed(self):
        self.assertIsNone(support.status(self.settings, "a" * 64))
        invalid: list[dict] = [
            dict(inputs={}),
            dict(admitted=False),
            dict(executable=True),
            dict(shifts_applied=True),
        ]
        for edit in invalid:
            ref = write_object(self.settings, self.settings.reports / support.FOLDER, self.snapshot | edit)
            with self.assertRaisesRegex(ValueError, "status"):
                support.status(self.settings, ref["sha256"])

    def test_same_day_alone_never_links_other_versions(self):
        evidence = dict(rows=[dict(stock_code="S")])
        root = self.settings.reports
        file = write_object(self.settings, root, dict(evidence=evidence))
        parent = dict(
            info=dict(days=1),
            selection=dict(members=[dict(day="d", source="frozen")]),
            inputs=dict(days=[dict(day="d", receipt=file)], summary=dict(prices=dict(affected=1))),
        )
        d = dict(day="d", manifest=file, source="frozen")
        conflict = dict(days=[d], summary=dict(affected=1))
        self.assertEqual(support._link_days(self.reader, parent, conflict), {("d", "S")})
        other = write_object(self.settings, root, dict(evidence=dict(rows=[])))
        for patch_item in (dict(source="other"), dict(day="e"), dict(manifest=other)):
            with self.assertRaises(ValueError):
                support._link_days(self.reader, parent, conflict | dict(days=[d | patch_item]))

    def test_offsets_are_evidence_only_and_must_be_adjacent(self):
        first: dict = dict(
            time="2025-01-02 10:00",
            ifind_minus_panda_shares=300,
            ifind_minus_panda_cents=1000000,
            panda=dict(volume=0),
        )
        second = first | dict(
            time="2025-01-02 10:01", ifind_minus_panda_shares=-300, ifind_minus_panda_cents=-999923
        )
        row = dict(day="2025-01-02", stock_code="S", status="disputed", differences=[first, second])
        seen = support._adjacent([row])
        self.assertEqual((seen[0]["shares"], seen[0]["gap_fen"], seen[0]["first_empty"]), (300, 77, True))
        for changes in (
            [],
            [first],
            [first, second | dict(ifind_minus_panda_shares=-299)],
            [first | dict(time="2025-01-02 11:30"), second | dict(time="2025-01-02 13:01")],
            [first, second | dict(time="2025-01-02 10:02")],
        ):
            with self.assertRaises(ValueError):
                support._adjacent([row | dict(differences=changes)])
        self.assertEqual(first["panda"]["volume"], 0)
