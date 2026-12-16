"""Only known immutable receipts can select the pre-redaction evidence contract."""

import unittest

from quant_core import minute_boundary_followup, minute_day_review, minute_replay_rules as replay
from quant_core import minute_snapshot_review_store, minute_unit_review
from quant_core.infra.hashing import fingerprint


class LegacyReceipts(unittest.TestCase):
    def test_replay_only_for_an_exact_reader_set_and_specific_old_receipt(self):
        sources = (
            minute_boundary_followup.rules,
            minute_day_review._rules,
            minute_snapshot_review_store.rules,
            minute_unit_review._rules,
        )
        for rules in sources:
            with self.subTest(reader=rules.__module__):
                live = rules()
                known, previous = replay._REPLAYS[fingerprint(live)]
                receipt = next(iter(known))
                self.assertEqual(replay.for_receipt(live, receipt), live | previous)
                self.assertNotEqual(replay.for_receipt(live, receipt), live)
                self.assertEqual(rules(), live)
                for other in (None, "0" * 64):
                    self.assertIs(replay.for_receipt(live, other), live)
                for name in live:
                    changed = live | {name: "0" * 64}
                    self.assertIs(replay.for_receipt(changed, receipt), changed)

    def test_unrelated_reader_cannot_use_a_snapshot_receipt(self):
        snapshots = minute_snapshot_review_store.rules()
        ref = next(iter(replay._REPLAYS[fingerprint(snapshots)][0]))
        units = minute_unit_review._rules()
        self.assertIs(replay.for_receipt(units, ref), units)
