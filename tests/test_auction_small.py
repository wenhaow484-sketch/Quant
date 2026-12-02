import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

from quant_core.auction_preview import CNY_SCALES, SHARE_SCALES, displayed, preview_observation, scoped_preview_rows
from quant_core.ifind_mcp_auction_rows import AMT, VOL
from quant_core.market_factor_store import write_object
from quant_core.opening_auction import FIELDS, KIND, catalog, publish_day, read_auction, releases, request_body


class SmallAuctionTests(unittest.TestCase):
    def test_alias_requires_effective_date_stable_identity_and_consistent_price(self):
        old, new = "300114.SZ", "302132.SZ"
        daily = {c: SimpleNamespace(open=11.62, volume_shares=200_000, amount_cny=4_000_000,
                    is_suspended=False, identity_warning=False,security_id=sid)
                 for c,sid in ((old,"SZSE:300114"),("000001.SZ","SZSE:000001"))}
        def receive(day, qty, amt):
            header = f"|证券代码|日期|{VOL}（单位：股）|{AMT}（单位：元）|\n|---|---|---|---|"
            answer = header+f"\n|{new}|{day}|{qty}|{amt}|\n|000001.SZ|{day}|100|1162|"
            return dict(requested_day=day,result={"content":[{"text":json.dumps({"code":1,"data":{"answer":answer}})}]})
        before = "2020-01-03"
        self.assertEqual(set(scoped_preview_rows(receive(before,36200,420644),before,set(daily),daily)),set(daily))
        self.assertNotIn(old,scoped_preview_rows(receive(before,36200,410000),before,set(daily),daily))
        after="2025-02-17"
        self.assertNotIn(old,scoped_preview_rows(receive(after,36200,420644),after,set(daily),daily))
        daily[old].identity_warning=True
        self.assertEqual(set(scoped_preview_rows(receive(before,36200,420644),before,set(daily),daily)),{"000001.SZ"})

    def test_rounded_preview_and_ambiguous_shares(self):
        row = SimpleNamespace(open=12.38, volume_shares=5_000_000, amount_cny=500_000_000,
                              is_suspended=False, identity_warning=False)
        vol = displayed("164.1221", "万股", SHARE_SCALES)
        amt = displayed("2031.8316", "万元", CNY_SCALES)
        result = preview_observation(row, vol, amt)
        self.assertEqual((result[1], result[2], result[-1]), (1_641_221, Decimal("20318315.98"), "traded"))
        for bad in [displayed("0.0164", "亿股", SHARE_SCALES), None]:
            self.assertEqual(preview_observation(row, bad, amt)[1:3], (None, None))
        self.assertEqual(preview_observation(row, vol, displayed("9999.1234", "万元", CNY_SCALES))[1:3],
                         (None, None))
        self.assertEqual(preview_observation(row, None, None)[-1], "missing_value")

    def test_mixed_source_partition_and_legacy_projection(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            s = SimpleNamespace(warehouse=base, raw=base/"raw", reports=base/"reports",
                                core=base/"core", state=base/"state")
            s.state.mkdir()
            def basic(day, codes):
                return write_object(s, s.raw/"ifind"/KIND/day, dict(endpoint="basic_data_service",
                    query=request_body(day,codes), received_at=f"{day}T10:00:00+00:00",
                    result=dict(errorcode=0,tables=[dict(thscode=c,table={FIELDS[0]:[100], FIELDS[1]:[125]})
                                                   for c in codes])))
            day = "2025-05-08"
            codes = ["000001.SZ","600000.SH","600001.SH","600002.SH"]
            universe = pd.DataFrame([dict(stock_code=c,security_id=c,open=1.25, volume_shares=1_000_000,
                              amount_cny=2_000_000,is_suspended=False,identity_warning=False) for c in codes])
            for old in ("2025-04-01", "2025-05-07"):
                publish_day(s,old,{},universe,[basic(old,codes)])
            header = f"|证券代码|日期|{VOL}（单位：万股）|{AMT}（单位：万元）|\n|---|---|---|---|"
            answer = header+"\n|600000.SH|20250508|0.1|0.125|\n|600001.SH|20250508|0|0|\n|600002.SH|20250508|--|--|"
            data = {"code":1, "data":{"answer":answer}}
            raw = write_object(s, s.raw/"ifind_mcp"/KIND/day, dict(provider="ifind_stock_mcp",
                    endpoint="get_stock_performance",requested_day=day,query="、".join(codes[1:]),
                    received_at=day+"T10:00:00+00:00", result={"content":[{"text":json.dumps(data)}]}))
            quality = dict(by_volume_unit={u:{"numeric":2,"volume_diff":0} for u in ("万股","股")},
                           counts={"calibrated_resolved":2,"calibrated_wrong":0})
            ref = write_object(s,s.reports/"tests",dict(endpoint="stock_mcp_auction_preview_day",
                    day=day,indicators=list(FIELDS),calibration=write_object(s,s.reports/"tests",quality),
                    batches=[{"ref":raw,"codes":codes[1:]}]))
            publish_day(s,day,{},universe,[basic(day,codes[:1]),ref])
            with catalog(s) as db:
                rows=db.execute("select stock_code,amount_basis,auction_amount_cny from opening_auction_daily "
                                "where trade_date=? order by stock_code",[day]).fetchall()
                self.assertEqual(rows,[(codes[0],"provider_reported",125),(codes[1],"shares_times_unadjusted_open",1250),
                                       (codes[2],"reported_zero",0),(codes[3],None,None)])
                self.assertEqual(db.execute("select count(*) from opening_auction_daily where amount_basis='provider_reported'").fetchone()[0],9)
            for d,expected in [(old,"provider_reported"),(day,"shares_times_unadjusted_open")]:
                detail, = read_auction(s,releases(s)[d]["ref"],codes[1])
                self.assertEqual(detail["amount_basis"],expected)
