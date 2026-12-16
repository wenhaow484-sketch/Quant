"""Offline adapter, state and financial presentation regression tests."""
from datetime import date
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

import duckdb
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from legacy_ui import backtest as bt
from legacy_ui.data import Catalog, Reader, Ref, Research, SourceError, stock_code
from legacy_ui.workspace import Workspace, validate_draft


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.warehouse = self.root / "research"
        self.warehouse.mkdir()
        self.reader = Reader(self.warehouse)

    def file(self, name, body):
        path = self.warehouse / name
        path.write_bytes(body)
        return Ref(name, hashlib.sha256(body).hexdigest())

    def test_read_rejects_missing_tampered_and_escaped_sources(self):
        ref = self.file("source.json", b'{"research_ready":false}')
        self.assertIs(self.reader.read(ref)["research_ready"], False)
        (self.warehouse / ref.path).write_bytes(b'{"research_ready":true}')
        for invalid in (ref, Ref("../source.json", ref.sha256), Ref("missing.json", ref.sha256)):
            with self.subTest(invalid=invalid), self.assertRaises(SourceError):
                self.reader.read(invalid)

    def test_version_conflicts_cannot_fall_back_to_other_results(self):
        ref = Ref("model.json", "0" * 64)
        wrong = Ref("model.json", "1" * 64)
        review = Ref("review.json", "2" * 64)
        catalog = Catalog(self.reader)
        entries = {review: {"source": {"path": wrong.path, "sha256": wrong.sha256}}}
        with self.assertRaisesRegex(SourceError, "哈希冲突"):
            catalog.compatible(entries, "source", ref)
        history = self.file("history.json", json.dumps({"research_ready": False, "pass": True}).encode())
        catalog.models[ref] = {"acceptance": vars(history)}
        catalog.reviews = entries
        with self.assertRaisesRegex(SourceError, "引用冲突"):
            Research(catalog, ref, review)

    def test_bound_parameters_and_limit(self):
        path = self.warehouse / "rows.parquet"
        with duckdb.connect() as con:
            con.sql("SELECT range AS value FROM range(7000)").write_parquet(str(path))
        ref = Ref(path.name, hashlib.sha256(path.read_bytes()).hexdigest())
        rows = self.reader.query("bound", "SELECT value FROM read_parquet(?) WHERE value=?", [[ref]], (12,))
        self.assertEqual(rows.value.tolist(), [12])
        with self.assertRaisesRegex(SourceError, "超过"):
            self.reader.query("limit", "SELECT * FROM read_parquet(?)", [[ref]])
        with self.assertRaises(ValueError):
            stock_code("600811.SH' OR '1'='1")
        self.assertEqual(stock_code(" 600811.sh "), "600811.SH")

    def test_nav_filter_keeps_frozen_path_peak_and_initial_basis(self):
        path = self.warehouse / "nav.parquet"
        with duckdb.connect() as con:
            con.sql("""SELECT * FROM (VALUES
                (DATE '2025-01-02', 'xgb', 0, 'base', 110.0, 2.0),
                (DATE '2025-01-03', 'xgb', 0, 'base', 90.0, 3.0),
                (DATE '2025-01-03', 'momentum', 0, 'base', 120.0, 1.0)
                ) AS x(date,strategy,phase,scenario,equity,costs)""").write_parquet(str(path))
        ref = Ref(path.name, hashlib.sha256(path.read_bytes()).hexdigest())
        research = SimpleNamespace(
            review={"initial_cash": 100}, output=lambda *_: ref,
            query=lambda name, sql, *groups, parameters: self.reader.query(name, sql, groups, parameters))
        day = date(2025, 1, 3)
        rows = bt.nav(research, ["xgb", "momentum"], "base", 0, day, day).set_index("strategy")
        self.assertEqual(rows.loc["xgb", "nav"], .9)
        self.assertAlmostEqual(rows.loc["xgb", "drawdown"], 90/110-1)
        self.assertEqual(rows.loc["xgb", "cumulative_cost"], 5)
        self.assertEqual(rows.loc["momentum", "nav"], 1.2)

    def test_workspace_create_update_delete_and_reopen(self):
        workspace = Workspace(self.root, self.warehouse)
        for kind in ("note", "view", "draft"):
            key = workspace.save(kind, "first", {"example": "内容"})
            workspace.save(kind, "edited", {"example": "更新"}, key)
            saved = Workspace(self.root, self.warehouse).list(kind)
            self.assertEqual([(x["id"], x["name"], x["payload"]) for x in saved],
                             [(key, "edited", {"example": "更新"})])
            workspace.delete(kind, key)
            self.assertEqual(workspace.list(kind), [])
        self.assertEqual(list(self.warehouse.iterdir()), [])
        with self.assertRaises(ValueError):
            Workspace(self.root, self.root)

    def test_draft_bounds_and_matching_execution(self):
        config = dict(commission=.0003, minimum=5, stamp=.0005, slippage=.001,
                      liquidity=.01, limit_buffer=0)
        review = {"hold_market_days": 20, "execution": {"base": config}, "backtest": {"xgb": {}}}
        research = SimpleNamespace(provenance={"model": "a"}, review=review,
                                   start=date(2025, 1, 1), end=date(2025, 3, 1))
        draft = dict(config, versions=research.provenance, strategy="xgb", top_n=4, hold_days=20, phase=0,
                     start="2025-01-01", end="2025-03-01", hypothesis="")
        self.assertEqual(validate_draft(draft, research), draft)
        self.assertEqual(bt.frozen_scenario(review, draft), "base")
        for changes in ({"top_n": 10}, {"hold_days": 21}, {"limit_buffer": .01}):
            self.assertIsNone(bt.frozen_scenario(review, draft | changes))
        for changes in ({"top_n": True}, {"phase": 21}, {"start": "2024-01-01"}, {"versions": {}},
                        {"commission": float("nan")}, {"strategy": "arbitrary"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_draft(draft | changes, research)


if __name__ == "__main__":
    unittest.main()
