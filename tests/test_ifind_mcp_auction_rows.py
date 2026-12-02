import base64
import json
import unittest

from quant_core.ifind_mcp_auction_rows import AMT, VOL, export_rows, volume_only_rows


def response(answer, date="20260514"):
    data = {"answer":answer, "indicators_params":{
        VOL:{"单位":" 股","交易日期":date}, AMT:{"单位":" 元","交易日期":date}}}
    return {"requested_day":"2026-05-14", "result":{"content":[
        {"type":"text","text":json.dumps({"code":1,"data":data})}]}}


def export(text):
    return {"content_b64":base64.b64encode(text.encode("utf-8-sig")).decode()}


class StockAuctionMcpTest(unittest.TestCase):
    def test_replay_volume_only_requires_dedicated_indicator_and_preserves_unknown(self):
        raw=response("")
        body=json.loads(raw["result"]["content"][0]["text"])
        fields=body["data"]["indicators_params"]
        del fields[AMT]
        raw["result"]["content"][0]["text"]=json.dumps(body)
        csv=export(f"证券代码,日期,{VOL}\n000001.SZ,20260514,12500\n600000.SH,20260514,0\n000002.SZ,20260514,")
        self.assertEqual(volume_only_rows(raw,csv),{("2026-05-14","000001.SZ"):12500,
                         ("2026-05-14","600000.SH"):0,("2026-05-14","000002.SZ"):None})
        fields["成交量"]=fields.pop(VOL)
        raw["result"]["content"][0]["text"]=json.dumps(body)
        with self.assertRaisesRegex(ValueError,"wrong_dedicated"):
            volume_only_rows(raw,csv)

    def test_csv_precision_and_membership_table(self):
        text = f"证券代码,证券简称,日期,{AMT},{VOL},所属板块\n300873.SZ,海晨股份,20260514,332310,15900,深证A股\n300873.SZ,海晨股份,深证A股"
        self.assertEqual(list(export_rows(response(""),export(text))),
                         [("300873.SZ","2026-05-14","15900","332310")])

    def test_zero_is_distinct_from_missing_and_date_must_be_echoed(self):
        text=f"证券代码,{VOL},{AMT}\n000001.SZ,0,0\n600000.SH,,"
        rows=list(export_rows(response(""),export(text)))
        self.assertEqual(rows[0][2:],("0","0"))
        self.assertEqual(rows[1][2:],(None,None))
        with self.assertRaisesRegex(ValueError,"unverified_export_date"):
            list(export_rows(response("","最新"),export(text)))

    def test_rounded_markdown_and_duplicate_rows_are_rejected(self):
        answer=f"|证券代码|日期|{VOL}（单位：万股）|{AMT}（单位：亿元）|\n|---|---|---|---|\n|300873.SZ|20260514|1.59|0.0033|"
        with self.assertRaises(ValueError):
            list(export_rows(response(answer)))
        text=f"证券代码,日期,{VOL},{AMT}\n"+("300873.SZ,20260514,15900,332310\n"*2)
        with self.assertRaisesRegex(ValueError,"duplicate"):
            list(export_rows(response(""),export(text)))
