import unittest
from unittest.mock import Mock

from quant_core.ths_index_provider import (
    DIRECTORIES, HQ_FIELDS, LIFECYCLE_FIELDS, POOL_FIELDS, SCREEN_DAY, ThsIndexProvider, quote_rows,
)


def directory_client(day, recorded_day=None):
    def request(endpoint, body):
        if endpoint == "data_pool":
            is_concept = body["functionpara"]["blockname"] == DIRECTORIES["concept"]
            codes = ["883303.TI", "886058.TI"] if is_concept else ["881271.TI"]
            names = ["上证380成份股", "华为昇腾"] if is_concept else ["IT服务"]
            days = [(recorded_day or day).replace("-", "/")] * len(codes)
            table = dict(zip(POOL_FIELDS, (days, codes, names, names), strict=True))
            return {"errorcode": 0, "dataVol": len(codes) * 4, "tables": [{"table": table}]}
        if endpoint == "basic_data_service":
            tables = []
            for code in body["codes"].split(","):
                first = "20240629" if code == "881271.TI" else "20231025"
                fields = dict(zip(LIFECYCLE_FIELDS, ([first], [None]), strict=True))
                tables.append({"thscode": code, "table": fields})
            return {"errorcode": 0, "dataVol": len(tables), "tables": tables}
        raise AssertionError(endpoint)

    client = Mock()
    client.request.side_effect = request
    return client


class IndexProviderTests(unittest.TestCase):
    def test_dated_catalogue_and_evidence_preserve_distinct_roles(self):
        rows, raw = ThsIndexProvider(directory_client(SCREEN_DAY)).directory(SCREEN_DAY)
        grouped = {(r["index_code"], r["group"]): r for r in rows}
        self.assertEqual(grouped["881271.TI", "industry"]["start_date"], "2024-06-29")
        self.assertEqual(grouped["886058.TI", "concept"]["block_code"], "001042_309090")
        self.assertEqual(grouped["886058.TI", "combined"]["priority"], 1)
        self.assertIn("sample", grouped["883900.TI", "wind"]["scope"])
        self.assertNotIn(("883303.TI", "concept"), grouped)
        self.assertIn("883303.TI", raw["requests"][0]["response"]["tables"][0]["table"][POOL_FIELDS[1]])
        self.assertEqual(raw["dataVol"], 16)

    def test_historical_directory_does_not_backdate_desktop_categories(self):
        day = "2020-01-02"
        rows, _ = ThsIndexProvider(directory_client(day)).directory(day)
        self.assertEqual({row["group"] for row in rows}, {"industry", "concept"})
        self.assertTrue(all(row["directory_as_of"] == day for row in rows))
        with self.assertRaisesRegex(ValueError, "date or uniqueness"):
            ThsIndexProvider(directory_client(day, recorded_day=SCREEN_DAY)).directory(day)

    def test_unfilled_quota_and_quote_requests(self):
        client = Mock()
        client.request.return_value = {"errorcode": 0, "tables": {
            "BasicDataStat": {"usage": 5, "limit": 10}, "QuotesDataStat": {"usage": 1, "limit": 20},
        }}
        provider = ThsIndexProvider(client)
        self.assertEqual(provider.quota()["market"], {"limit": 20, "used": 1, "remaining": 19})
        provider.quotes(["881271.TI"], SCREEN_DAY, SCREEN_DAY)
        body = client.request.call_args.args[1]["reqBody"]
        self.assertEqual(body["functionpara"], {"Fill": "Blank"})
        self.assertIn("amt", body["indicators"].split(","))
        with self.assertRaises(ValueError):
            provider.quotes(["881271.TI", "881271.TI"], SCREEN_DAY, SCREEN_DAY)

    def test_null_fields_and_missing_indices_remain_unknown(self):
        columns = {field: [None] if field == "amt" else [3] for field in HQ_FIELDS}
        table = {"thscode": "881271.TI", "table": columns, "time": [SCREEN_DAY]}
        payload = {"errorcode": 0, "tables": [table]}
        codes = ["881271.TI", "886058.TI"]
        rows = quote_rows(payload, codes, SCREEN_DAY, SCREEN_DAY)
        self.assertEqual([(r["index_code"], r["amount"]) for r in rows], [("881271.TI", None)])
        with self.assertRaisesRegex(ValueError, "unexpected quote index"):
            quote_rows(payload, ["886058.TI"], SCREEN_DAY, SCREEN_DAY)
        payload["tables"].append(table)
        with self.assertRaisesRegex(ValueError, "date or uniqueness"):
            quote_rows(payload, codes, SCREEN_DAY, SCREEN_DAY)
        columns["close"] = []
        with self.assertRaisesRegex(ValueError, "column lengths"):
            quote_rows(payload, codes, SCREEN_DAY, SCREEN_DAY)
