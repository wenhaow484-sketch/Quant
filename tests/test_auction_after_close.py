from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pandas as pd

from quant_core import auction_after_close as ac
from quant_core.opening_auction import read_auction, releases


DAY = "2026-12-01"
ACTIVE, SECOND, HALTED, ZERO, LATE = ("600000.SH", "300873.SZ", "002717.SZ", "000001.SZ", "600519.SH")


def block(code, stamp, volume, cash):
    return dict(thscode=code, time=[DAY + " " + stamp], table=dict(volume=[volume], amount=[cash]))


class AuctionAfterCloseTest(unittest.TestCase):
    def test_third_source_only_for_unresolved_and_preserves_conflicting_share_count(self):
        codes = [ACTIVE, SECOND, LATE]
        roster = pd.DataFrame(dict(stock_code=codes, security_id=codes, is_suspended=False,
                                   identity_warning=False, volume_shares=10000, amount_cny=100000, open=10))
        client = Mock()
        client.request.side_effect = [
            dict(errorcode=0, dataVol=4, tables=[block(ACTIVE,"09:30",100,1000), block(SECOND,"09:30",99,1200)]),
            dict(errorcode=0, dataVol=0, tables=[])]
        with TemporaryDirectory(dir=".") as tmp:
            root = Path(tmp).resolve()
            s = SimpleNamespace(warehouse=root, state=root/"state", core=root/"core", raw=root/"raw",
                                reports=root/"reports", data_root=root.parent)
            s.state.mkdir()
            raw = dict(received_at="2026-12-01T12:30:00Z", cells=4)
            ref = ac.write_object(s, s.raw, raw)
            with patch.object(ac,"day_reference",return_value=roster), patch.object(ac, "dedicated_packet",
                    return_value=({SECOND:(100,1000), LATE:(100,1000)},ref,raw)) as fallback:
                result = ac.collect_day(s, client, DAY, {}, DAY, dedicated=True)
                self.assertEqual(set(fallback.call_args.args[-1]), {SECOND, LATE})
                self.assertEqual(result["gaps"], 1)
                values = {r["stock_code"]:r for r in read_auction(s,result["manifest"],None,10)}
                self.assertEqual(values[SECOND]["status"], "daily_price_conflict")
                self.assertEqual(values[LATE]["source_channel"], ac.BASIC)
                self.assertEqual(values[ACTIVE]["source_channel"], ac.HF)

    def test_snapshot_latest_and_timestamp_guard(self):
        b = dict(thscode=ACTIVE, time=[DAY+" 09:29:56", DAY+" 09:29:01"],
                 table=dict(volume=[110,90],amount=[1100,900]))
        response = dict(errorcode=0, tables=[b])
        self.assertEqual(ac.decode(ac.SNAP,DAY,[ACTIVE],response)[ACTIVE],(110,1100))
        b["time"][0] = DAY+" 09:30:00"
        with self.assertRaises(ValueError):
            ac.decode(ac.SNAP,DAY,[ACTIVE],response)
        with self.assertRaises(ValueError):
            ac.decode(ac.HF,DAY,[ACTIVE],response)
        self.assertEqual(ac.decode(ac.HF,DAY,[HALTED],dict(errorcode=0,tables=[dict(thscode=HALTED)])),{HALTED:None})

    def test_formal_readback_resume_and_only_gaps_rechecked(self):
        codes = [ACTIVE, SECOND, HALTED, ZERO, LATE]
        roster = pd.DataFrame(dict(stock_code=codes, security_id=codes, is_suspended=[False,False,True,False,False],
                                   identity_warning=False, volume_shares=10000, amount_cny=100000, open=10))
        fixed = False
        calls = []

        def request(channel, body):
            batch = body["codes"].split(",")
            calls.append((channel,set(batch)))
            rows = []
            for code in batch:
                if code == HALTED:
                    rows.append(dict(thscode=code))
                elif code == ACTIVE or (code == SECOND and channel == ac.SNAP) or (fixed and code == LATE):
                    tm = "09:30" if channel==ac.HF else "09:29:42"
                    rows.append(block(code,tm,100,1000))
                elif code == SECOND:
                    rows.append(block(code,"09:30",100,2000))
                elif code == ZERO:
                    rows.append(block(code,"09:30",0,0))
            return dict(errorcode=0,tables=rows,dataVol=2*len(rows))

        # Keep the temporary warehouse short enough for DuckDB on sandboxed Windows.
        with TemporaryDirectory(dir=".") as tmp:
            root=Path(tmp).resolve()
            s=SimpleNamespace(warehouse=root, state=root/"state", core=root/"core", raw=root/"raw",
                              reports=root/"reports", data_root=root.parent)
            s.state.mkdir()
            client=Mock()
            client.request.side_effect=request
            with patch.object(ac,"day_reference",return_value=roster):
                first=ac.collect_day(s,client,DAY,{},DAY)
                self.assertEqual(calls,[(ac.HF,set(codes)),(ac.SNAP,{SECOND,LATE})])
                self.assertEqual(first["gaps"],1)
                e=releases(s)[DAY]
                rows={r["stock_code"]:r for r in read_auction(s,e["ref"],None,10)}
                self.assertEqual(rows[SECOND]["source_channel"],ac.SNAP)
                self.assertEqual(rows[ZERO]["status"],"no_trade")
                self.assertEqual(rows[HALTED]["status"],"suspended_missing_auction")
                self.assertIsNone(rows[LATE]["auction_volume_shares"])
                self.assertEqual(ac.collect_day(s,client,DAY,{},DAY)["manifest"],first["manifest"])
                self.assertEqual(len(calls),2)
                fixed=True
                second=ac.collect_day(s,client,DAY,{},"2026-12-02",e)
                self.assertEqual(second["gaps"],0)
                self.assertEqual(calls[2:],[(ac.HF,{LATE})])
                final={r["stock_code"]:r for r in read_auction(s,second["manifest"],None,10)}
                self.assertEqual(final[LATE]["auction_amount_cny"],1000)
                self.assertEqual(rows[SECOND]["raw_sha256"],final[SECOND]["raw_sha256"])

    def test_daily_roster_waits_and_skips_existing(self):
        with TemporaryDirectory() as tmp:
            s=SimpleNamespace(state=Path(tmp),warehouse=Path(tmp),data_root=Path(tmp))
            plan=dict(dates=["2026-11-30",DAY],through=DAY,new=[DAY])
            with patch.object(ac,"closing_plan",return_value=plan), patch.object(ac,"releases",return_value={}), \
                    patch.object(ac,"collect_day") as collect:
                res=ac.run(s, now=datetime(2026,12,1,13,tzinfo=timezone.utc))
                self.assertEqual(res["waiting_for_daily"],[DAY])
                collect.assert_not_called()
            plan["new"]=[]
            with patch.object(ac,"closing_plan",return_value=plan), patch.object(ac,"releases",return_value={DAY:{"flagged":0}}), \
                    patch.object(ac,"collect_day") as collect:
                self.assertEqual(ac.run(s)["published"],[])
                collect.assert_not_called()

    def test_explicit_high_frequency_quota_falls_back_to_snapshot(self):
        with TemporaryDirectory(dir=".") as tmp:
            root = Path(tmp).resolve()
            s = SimpleNamespace(warehouse=root, state=root/"state", core=root/"core",
                                raw=root/"raw", reports=root/"reports", data_root=root.parent)
            s.state.mkdir()
            roster = pd.DataFrame(dict(stock_code=[ACTIVE], security_id=[ACTIVE], open=10,
                                       is_suspended=False, identity_warning=False,
                                       volume_shares=1000, amount_cny=10000))
            client = Mock()
            client.request.side_effect = [ac.ServiceError("monthly_quota",-4318), dict(
                errorcode=0, dataVol=2, tables=[block(ACTIVE,"09:29:58",120,1200)])]
            with patch.object(ac,"day_reference",return_value=roster):
                result = ac.collect_day(s,client,DAY,{},DAY)
            row, = read_auction(s,result["manifest"],ACTIVE)
            self.assertEqual((row["source_channel"],row["auction_volume_shares"]),(ac.SNAP,120))
