import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from quant_core import ths_index_amounts as amounts, ths_index_store as store


class AmountSupplementTests(unittest.TestCase):
    def test_missing_cells_are_exactly_partitioned_even_with_holes(self):
        days = ["2022-01-04", "2022-01-05", "2022-01-06"]
        wanted = {("885950.TI", days[0]): 3, ("885950.TI", days[2]): 5, ("881141.TI", days[2]): 9}
        rectangles = list(amounts._batches(days, wanted))
        requested = [(code, day) for span, batch in rectangles for code in batch for day in span]
        self.assertEqual(set(requested), set(wanted))
        self.assertEqual(len(requested), len(wanted))
        self.assertEqual(list(amounts._within_budget(days, ["first","second","third"], 5)),
                         [(days, ["first"]), (days[1:], ["second"])])

    def test_vendor_gap_and_zero_or_conflicting_volume(self):
        day = "2022-01-04"
        target = {(f"88500{i}.TI", day): vol for i, vol in enumerate([0, 67, 0, 3])}
        payload = {"errorcode": 0, "tables": [
            {"thscode": f"88500{i}.TI", "time": [day], "table": {amounts.INDICATOR: [v]}}
            for i, v in enumerate([0, 0, 30])
        ]}
        rows = amounts._parse(payload, target, "sha", "fetched_at")
        self.assertEqual([r["status"] for r in rows],
                         ["verified", "inconsistent_amount", "inconsistent_amount", "source_gap"])
        self.assertEqual([r["amount"] for r in rows], [0, None, None, None])
        payload["tables"].append(payload["tables"][0])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            amounts._parse(payload, target, "sha", "fetched_at")

    def test_budget_resume_amount_provenance_and_preserved_hq(self):
        day = "2022-01-04"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            s = SimpleNamespace(warehouse=root, raw=root/"raw", state=root/"state", core=root/"core")
            hq = store.save_raw(s, "quotes", {}, {"fixture": True}, day)
            codes = ["881141.TI", "885497.TI", "885950.TI"]
            rows = [{"trade_date": day, "index_code": code, **dict.fromkeys(store.QUOTE_FIELDS, 123.0),
                     "amount": 15.0 if i == 1 else None, "all_fields": i == 1} for i, code in enumerate(codes)]
            store.save_partition(s, "quotes", "day", hq, rows, store.QUOTE_COLUMNS)
            provider = Mock()
            provider.quota.return_value = {"basic": {"remaining": 5000000, "limit": 5000000}}

            def request(endpoint, params):
                self.assertEqual(endpoint, "date_sequence")
                return {"errorcode": 0, "dataVol": 1, "tables": [
                    {"thscode": params["codes"], "time": [day], "table": {amounts.INDICATOR: [2800]}}
                ]}

            provider.client.request.side_effect = request
            with patch.object(amounts.job, "trading_days", return_value=[day]), \
                    patch.object(amounts.job, "latest_closed_day", return_value=day):
                first = amounts.run(s, provider, day, day, max_cells=1)
                self.assertEqual((first["status"], first["verified"]), ("batch_limit", 1))
                second = amounts.run(s, provider, day, day, max_cells=1)
                self.assertEqual((second["status"], second["verified"]), ("processed", 1))
                self.assertEqual(amounts.run(s, provider, day, day)["requested"], 0)
            current = store._quote_query(s, day, day, "select * from quotes order by index_code")
            self.assertEqual([r["amount"] for r in current], [2800, 15, 2800])
            self.assertEqual([r["hq_amount"] for r in current], [None, 15, None])
            self.assertEqual([r["amount_source"] for r in current], [amounts.INDICATOR, "history_data", amounts.INDICATOR])
            self.assertTrue(all(r["all_fields"] for r in current))
            record = store._decoded(s, current[0]["amount_receipt_id"])
            self.assertEqual(record["response"]["dataVol"], 1)
            self.assertEqual(store._decoded(s, hq)["response"], {"fixture": True})
            self.assertEqual(provider.client.request.call_count, 2)
