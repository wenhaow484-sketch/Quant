"""Monitor snapshot integrity and read-only behavior, using local synthetic references."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from quant_core import collection_checks as checks
from quant_core import collection_evidence as evidence
from quant_core import collection_receipts as refs
from quant_core.infra.hashing import fingerprint
from quant_core.infra.publication import PublicationReader, write_object


class MonitorReferences(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.settings = SimpleNamespace(warehouse=root, reports=root / "reports")
        self.reader = PublicationReader(self.settings)
        self.folder = root / "proofs"

    def test_strict_role_folders_and_parent_digests(self):
        a = "a" * 64
        b = "b" * 64
        ref = refs.reference("intraday", a, parent=b)
        self.assertTrue(ref["path"].endswith("/" + b + "/" + a + ".json"))
        for role, digest, parent in (("intraday", a, None), ("intraday", a, "../"), ("intraday", 123, a),
                                     ("notices", a, b), ("../runs", a, None), ("indexcheck", a+"a", None)):
            with self.assertRaises(ValueError):
                refs.reference(role, digest, parent=parent)
        bad = write_object(self.settings, self.folder, {"source_version": b})
        with self.assertRaisesRegex(ValueError, "unexpected_monitoring_path"):
            refs.summarize(self.reader, "intraday", bad)

    def test_required_parent_superseded_or_missing(self):
        a, b = dict(sha256="a"*64), dict(sha256="b"*64)
        for child, parent in (("matched", "intraday"), ("dayreview", "intraday"), ("bounds", "matched"),
                              ("units", "terminal"), ("boundary", "intraday"), ("extremes", "bounds")):
            for pins in ({}, {parent: b}):
                with self.assertRaisesRegex(ValueError, "parent_mismatch"):
                    evidence._check_links({child: dict(parent=a)}, pins)
        items = dict(matched=dict(parent=a, through="day", rows=240, active=30),
                     bounds=dict(parent=b, through="day", supplement=dict(total=240, active=30)))
        pins = dict(intraday=a, matched=b)
        evidence._check_links(items, pins)
        items["bounds"]["supplement"]["active"] += 1
        with self.assertRaisesRegex(ValueError, "population_mismatch"):
            evidence._check_links(items, pins)

    def test_unknown_units_require_same_population_and_anchor(self):
        a, b = dict(sha256="a"*64), dict(sha256="b"*64)
        pins = dict(intraday=a, matched=b, terminal=a)
        review = dict(parent=a, security_days=510, source_hash="scope", through="2026-11-24")
        with self.assertRaisesRegex(ValueError, "units_population"):
            evidence._check_links(dict(units=review), pins)
        items = dict(matched=dict(parent=a, through="2026-12-15", rows=240, active=30),
                     bounds=dict(parent=b, start="2024-01-01", through="2026-12-15", source_hash="scope",
                                 plain=dict(sessions_unknown=510), supplement=dict(total=240, active=30)))
        evidence._check_links(items | dict(units=review), pins)
        for change in (dict(security_days=509), dict(source_hash="other"), dict(through="2026-12-16")):
            with self.assertRaisesRegex(ValueError, "units_population"):
                evidence._check_links(items | dict(units=review | change), pins)

    def test_large_gaps_must_correspond_to_bound_population(self):
        a, b = dict(sha256="a"*64), dict(sha256="b"*64)
        pins = dict(intraday=a, matched=b, bounds=a)
        items = dict(matched=dict(parent=a, through="2026-12-15", rows=240, active=30),
                     bounds=dict(parent=b, start="2024-01-01", through="2026-12-15",
                                 distances=dict(plain=dict(million_yuan=17)), supplement=dict(total=240, active=30)))
        review = dict(parent=a, cases=17, through="2026-12-04")
        evidence._check_links(items | dict(extremes=review), pins)
        for change in (dict(cases=16), dict(through="2026-12-17")):
            with self.assertRaisesRegex(ValueError, "extremes_population"):
                evidence._check_links(items | dict(extremes=review | change), pins)

    def test_units_require_complete_replay_and_no_promotion(self):
        from quant_core import minute_unit_review as audit

        days = audit.source.DAYS
        ref = dict(sha256="a"*64)
        stats = dict(security_days=510, full_evidence=510, admitted_sessions=0,
                     by_day={k: dict(security_days=n) for k, n in days.items()}, counts_equal_plain=0,
                     counts_equal_post=480, independent_daily_equal=510, matches_final_amount=28)
        doc = dict(inputs=dict(contract=audit.CONTRACT, scope=days, witness=ref, scope_sha256="s"),
                   summary=stats, status="processed", complete=True, reason=None, comparisons=[], **audit.source.FLAGS)
        result = dict(status="verified", receipt=ref, complete=True, pilot="passed", remaining_tasks=0, summary=stats)
        with patch.object(audit, "verify", return_value=result):
            self.assertEqual(checks.units(self.reader, doc, ref)["security_days"], 510)
            for change in (dict(research_ready=True), dict(complete=False), dict(summary=stats | dict(full_evidence=1))):
                with self.assertRaises(ValueError):
                    checks.units(self.reader, doc | change, ref)
            stats["admitted_sessions"] = 1
            with self.assertRaises(ValueError):
                checks.units(self.reader, doc, ref)

    def test_payload_mutation_and_wrong_folder_fails(self):
        item = dict(historical_only=True, research_ready=False, replaces_minutes=False, files={})
        item["payload_sha256"] = fingerprint(item)
        checks._files(self.reader, item, (), self.folder)
        for change in (dict(historical_only=False), dict(research_ready=True), dict(a=1)):
            with self.assertRaises(ValueError):
                checks._files(self.reader, item | change, (), self.folder)
        ref = write_object(self.settings, self.folder, {"x": 1})
        doc = dict(historical_only=True, research_ready=False, replaces_minutes=False, files={"plain": ref})
        doc["payload_sha256"] = fingerprint(doc)
        with self.assertRaisesRegex(ValueError, "wrong_file_path"):
            checks._files(self.reader, doc, ["plain"], self.folder)

    def test_stats_never_reduce_unknowns_to_traded(self):
        stats = dict(total=480, sessions=2, unknown_units=240, sessions_unknown=1, differences=4,
                     ledger_rows=244, below=2, above=1, flat=1, over_yuan=3, active=109,
                     sessions_over_yuan=1, sessions_active=1, invalid=0, incomplete=0, max_gap_fen=200)
        checks._validate_stats(stats)
        for change in (dict(total=240), dict(ledger_rows=4), dict(over_yuan=4), dict(sessions_unknown=0),
                       dict(flat=4), dict(active=241), dict(incomplete=1), dict(invalid=True), dict(above=-1)):
            with self.assertRaises(ValueError):
                checks._validate_stats(stats | change)

    def test_missing_or_repeated_intraday_keys_and_untrusted_summary(self):
        source = write_object(self.settings, self.folder, dict(version="old", summary={}))
        obj = dict(source=source, source_version="new", contract="minute-intraday-v1",
                   research_ready=False, replaces_minutes=False, complete=True, remaining=[], remaining_days=[],
                   unconfirmed=[], status="processed", registered_scope={}, summary={}, links=[])
        with self.assertRaisesRegex(ValueError, "invalid_monitoring_intraday"):
            refs._intraday(self.reader, obj)
        proof = write_object(self.settings, self.folder, dict(rows=[dict(day="a", stock_code="x", category="not_other")]))
        parent = write_object(self.settings, self.folder, dict(version="new", summary={}, evidence=proof))
        from quant_core import minute_intraday_store as store

        with patch.object(store, "summary", return_value={}):
            with self.assertRaisesRegex(ValueError, "monitoring_minute_missing"):
                refs._intraday(self.reader, obj | dict(source=parent))

    def test_two_generation_boundary_chain_keeps_raw_and_marker_distinct(self):
        from quant_core import minute_boundary_followup_run as followup

        def save(obj):
            return write_object(self.settings, self.folder, obj)

        chain = [save(dict(request=dict(day=str(i)), reply=save(dict(reply=i)))) for i in range(19)]
        parent = save(dict(complete=True))
        additions = []
        for i in (19, 20):
            request = dict(day="2026-02-"+str(i))
            additions.append(dict(request=request, receipt=save(dict(attempt=save(dict(request=request))))))
        stats = dict(securities=21, same_vendor_as_high_frequency=True, shifts_applied=False, supports_ifind=53,
                     supports_panda=0, uncertain=0, episodes=53)
        obj = dict(summary=stats, status="processed", research_ready=False, replaces_minutes=False,
                   replay=dict(source=parent, chain=chain), followups=additions)
        audit = dict(summary=stats, enabled=True, followup_count=2, reason=None, prefix_count=15)
        with patch.object(followup, "verify", return_value=audit):
            self.assertEqual(checks.boundary(self.reader, obj, save(obj))["parent"], parent)
            obj["followups"][0]["request"]["day"] = "2025-01-02"
            with self.assertRaises(ValueError):
                checks.boundary(self.reader, obj, save(obj))

    def test_invalidated_historical_summary_retains_previous_result(self):
        record = write_object(self.settings, self.folder, {"old": True})
        old = {"manifest": record, "inputs": {"items": {}, "refs": {}}}
        with (patch.object(evidence, "_current", return_value=old),
              patch.object(evidence, "summarize", side_effect=ValueError("untrusted")),
              patch.object(evidence, "update_pointer") as move):
            with self.assertRaisesRegex(ValueError, "untrusted"):
                evidence.publish(self.settings, {"notices": record})
            move.assert_not_called()
