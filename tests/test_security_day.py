"""Synthetic security-day bounds, sparse fills and publication cache invalidation."""

import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import duckdb
import pandas as pd

from quant_core.lake import sha256
from quant_core.published_experiments import PublicationReader
from quant_core.security_day import apply_fills, one, rows


class SecurityDayTest(unittest.TestCase):
    def test_filtered_cache_copies_revalidate_the_registered_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            reader = PublicationReader(SimpleNamespace(warehouse=root))
            path = root / "scores.parquet"
            with duckdb.connect() as con:
                con.execute(
                    "COPY (SELECT DATE '2024-01-02' trade_date, '000001.SZ' stock_code, "
                    "'id-1' security_id, 2 score) TO ? (FORMAT PARQUET)",
                    [str(path)],
                )
            ref = {"path": path.name, "sha256": sha256(path)}
            row = rows(reader, ref, "2024-01-02", "000001.SZ")
            row.loc[0, "score"] = 8
            self.assertEqual(one(rows(reader, ref, "2024-01-02", "000001.SZ"))["score"], 2)
            self.assertTrue(rows(reader, ref, "2024-01-03", "000001.SZ").empty)
            with self.assertRaises(ValueError):
                one(row, "different-id")
            path.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "哈希"):
                rows(reader, ref, "2024-01-02", "000001.SZ")

    def test_fill_preserves_published_values_and_detects_ambiguous_updates(self):
        values = {"parent_earnings_yield_ttm": None}
        changes = pd.DataFrame([{"factor": "ep", "new_value": -0.07}])
        apply_fills(values, changes, "factor")
        self.assertEqual(values["parent_earnings_yield_ttm"], -0.07)
        with self.assertRaises(ValueError):
            apply_fills(values, changes, "factor")
        with self.assertRaises(ValueError):
            apply_fills(values, pd.concat([changes, changes]), "factor")

    @unittest.skipUnless(find_spec("streamlit"), "Streamlit workbench environment required")
    def test_scores_stay_readable_without_a_training_input_manifest(self):
        from ui import lab_results

        reader = SimpleNamespace(file=lambda ref: "frozen.parquet")
        model = {"parts": {"2024-01": [{"sha256": "a" * 64}]}}
        scores = pd.DataFrame([{"stock_code": "000001.SZ", "rank": 7, "score": 0.051}])
        with (
            patch.object(lab_results, "select", side_effect=["2024-01", "2024-01-02"]),
            patch.object(lab_results, "text_field", return_value="000001.SZ"),
            patch("ui.security_day.score_days", return_value=["2024-01-02"]),
            patch("ui.security_day.score_table", return_value=scores),
            patch("ui.security_day.render_security_day") as inspect,
            patch.object(lab_results, "data_table") as show,
        ):
            lab_results.daily_scores(None, "orphan", reader, model, {}, None)
        pd.testing.assert_frame_equal(
            show.call_args.args[0], scores.set_axis(["股票", "排名", "预测分数"], axis=1)
        )
        inspect.assert_not_called()
