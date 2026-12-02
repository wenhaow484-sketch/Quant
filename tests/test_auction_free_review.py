from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import duckdb
import pandas as pd

from quant_core.auction_free_capture import collect
from quant_core.auction_free_publish import apply, publish, replay
from quant_core.auction_free_review import BASIC, DS, HF, capture, decode, folder, query
from quant_core.auction_reconciled import DaySelection, PUBLISHED_SCHEMA, priced_candidate
from quant_core.market_factor_store import update_pointer, write_object
from quant_core.market_month import file_reference
from quant_core.opening_auction import VOLUME, read_auction, register_partitions, releases, stage_partition
from quant_core.published_experiments import PublicationReader


DAY="2024-05-14"
CODES=["000001.SZ","600000.SH"]


def receipt(channel,codes,values):
    tables=[]
    for code,val in zip(codes,values):
        t=dict(thscode=code,table={VOLUME if channel!=HF else "volume":[val]})
        if channel!=BASIC:
            t["time"]=[DAY if channel==DS else DAY+" 09:30:00"]
        tables.append(t)
    return dict(provider="ifind_data_api",endpoint=channel,query=query(channel,DAY,codes),
                response=dict(errorcode=0,dataVol=len(tables),tables=tables),received_at="2026-12-01T00:51:00+08:00")


class FreeVolumeReviewTests(unittest.TestCase):
    def test_field_date_and_matching_security(self):
        for ch in (DS,BASIC,HF):
            raw=receipt(ch,CODES,[0,None])
            self.assertEqual(decode(raw,DAY,CODES),{CODES[0]:("zero",0),CODES[1]:("blank",None)})
            raw["response"]["tables"].pop()
            self.assertEqual(decode(raw,DAY,CODES)[CODES[1]],("missing_code",None))
            raw["response"]["tables"][0]["table"]={}
            self.assertEqual(decode(raw,DAY,CODES)[CODES[0]],("missing_field",None))
        for value in ("-1",1.5,"unavailable",float("inf")):
            self.assertEqual(decode(receipt(DS,CODES,[value,5]),DAY,CODES)[CODES[0]],("invalid",None))
        for ch in (DS,BASIC,HF):
            raw=receipt(ch,CODES,[1,2])
            raw["response"]["tables"][0]["time"]=["2024-05-13 09:31:00"]
            with self.assertRaises(ValueError):
                decode(raw,DAY,CODES)
        with self.assertRaises(ValueError):
            query(BASIC,"2020-01-02",CODES)
        with self.assertRaises(ValueError):
            query(DS,DAY,["000001.SZ","000001.BJ"])

    def test_zero_reported_amount_calculated_and_source_preserved(self):
        sample=dict(stock_code=CODES[0],security_id="abc",screen_volume_as_reported="9000",
                    auction_volume_shares=None,auction_amount_cny=None,status="screen_only_unconfirmed",
                    named_review_outcome="blank",screen_raw_sha256="screen")
        day=SimpleNamespace(stock_code=CODES[0],security_id="abc",open=10.15,volume_shares=130000,
                            amount_cny=2000000,identity_warning=False,is_suspended=False)
        for k,n,label in (("zero",0,"zero"),("positive",9000,"positive_agrees"),
                          ("positive",7900,"positive_revised"),("blank",None,"blank")):
            row=deepcopy(sample)
            status=apply(row,day,DS,{"sha256":"new"},"when",k,n)
            self.assertEqual((status,row["free_reported_volume_shares"]),(label,n))
            self.assertEqual((row["named_review_outcome"],row["screen_raw_sha256"]),("blank","screen"))
            if n is not None:
                self.assertEqual(row["auction_amount_cny"],Decimal("10.15")*n)
                self.assertEqual(row["amount_basis"],"shares_times_unadjusted_open" if n else "zero_from_reported_volume")
                with self.assertRaises(ValueError):
                    apply(row,day,BASIC,{"sha256":"extra"},"when",k,n)
            else:
                self.assertIsNone(row["auction_amount_cny"])
        for key,val in (("open",None),("identity_warning",True),("is_suspended",True),("security_id","different")):
            stock=SimpleNamespace(**(vars(day)|{key:val}))
            row=deepcopy(sample)
            self.assertEqual(apply(row,stock,DS,{"sha256":"new"},"when","positive",33),"daily_or_identity_unverified")
            self.assertIsNone(row["auction_volume_shares"])
            self.assertEqual(row["free_reported_volume_shares"],33)

    def test_resume_uses_original_packet_and_only_blank_can_be_queried_again(self):
        # On Windows the isolated OS temp directory can already occupy half of MAX_PATH.
        with TemporaryDirectory(dir=Path.cwd()) as temp:
            root=Path(temp)
            s=SimpleNamespace(warehouse=root,reports=root/"reports",raw=root/"raw")
            client=Mock()
            client.request.return_value=receipt(DS,CODES,[0,None])["response"]
            ref,_,_=capture(s,client,DS,DAY,CODES)
            self.assertEqual(capture(s,client,DS,DAY,CODES)[0],ref)
            self.assertEqual(client.request.call_count,1)
            client.request.return_value=receipt(BASIC,CODES[1:],[100])["response"]
            alternate,_,_=capture(s,client,BASIC,DAY,CODES[1:])
            batch=dict(members=2,packets=[
                dict(phase=0,channel=DS,codes=CODES,ref=ref,billed=2,counts={"zero":1,"blank":1}),
                dict(phase=1,channel=BASIC,codes=CODES[1:],ref=alternate,billed=1,counts={"positive":1})])
            values=replay(PublicationReader(s),DAY,batch)
            self.assertEqual([values[c][-1] for c in CODES],[0,100])
            batch["packets"].append(batch["packets"][-1])
            with self.assertRaises(ValueError):
                replay(PublicationReader(s),DAY,batch)

    def test_formal_catalog_keeps_earlier_rows_and_repeat_is_idempotent(self):
        with TemporaryDirectory(dir=Path.cwd()) as temp:
            base=Path(temp)
            s=SimpleNamespace(warehouse=base,raw=base/"raw",core=base/"core",state=base/"state",reports=base/"reports")
            s.state.mkdir()
            root=folder(s)
            reader=PublicationReader(s)
            codes=[*CODES,"600001.SH"]
            stocks=pd.DataFrame([dict(trade_date=DAY,stock_code=c,security_id=c,open=10.10,volume_shares=25000,
                                      amount_cny=260000,is_suspended=False,identity_warning=False) for c in codes])
            targets=pd.DataFrame([(DAY,c,500) for c in CODES],columns=["day","code","screen_shares"])
            with duckdb.connect() as db:
                db.from_df(stocks).to_parquet(str(base/"daily.parquet"))
                db.from_df(targets).to_parquet(str(base/"target.parquet"))
            sel=DaySelection(DAY,stocks)
            for c in codes:
                ch="smart_stock_picking" if c in CODES else "basic_data_service"
                if c in CODES:
                    sel.screen[c]=(500,5050)
                    sel.screen_digest[c]="original-screen"
                sel.put(c,priced_candidate(sel.daily[c],(500,5050),ch,"prior-raw","2026-11-30T12:00:00Z"))
            source=dict(kind="history",daily=file_reference(s,base/"daily.parquet"))
            old,body=stage_partition(s,DAY,source,[],"old",sel.frame("old"),PUBLISHED_SCHEMA,set(codes),
                                     raw_numeric_pairs=3,inherited_original=None)
            prior_day="2024-04-15"
            untouched=sel.frame("previous_month")
            untouched["trade_date"]=prior_day
            earlier,earlier_body=stage_partition(s,prior_day,source,[],"previous_month",untouched,
                                                 PUBLISHED_SCHEMA,set(codes),raw_numeric_pairs=3,inherited_original=None)
            register_partitions(s,[(old,body,None),(earlier,earlier_body,None)])
            parent=write_object(s,base/"old_reports",dict(manifests={DAY:old,prior_day:earlier},raw_numeric=6,
                                    expected=6,usable=2,statuses={k:2*n for k,n in body["coverage"].items()}))
            plan=dict(parent=parent,data=file_reference(s,base/"target.parquet"),days=1,target=2)
            plan_ref=write_object(s,root/"plans",plan)
            update_pointer(root/"plan.json",plan_ref)
            batches=[]
            for ch,group,v in ((DS,CODES[:1],0),(BASIC,CODES[1:],700)):
                client=Mock()
                client.request.return_value=receipt(ch,group,[v])["response"]
                raw,values,billed=capture(s,client,ch,DAY,group)
                batches.append(dict(raw=raw,channel=ch,day=DAY,codes=group,billed=billed,counts={values[group[0]][0]:1}))
            pilot=dict(plan=plan_ref,batches=batches,limits={DS:1000,BASIC:1000,HF:1000})
            update_pointer(root/"pilot.json",write_object(s,root/"pilots",pilot))
            with patch("quant_core.auction_free_capture.Client") as service:
                result=collect(s,1)
                service.return_value.request.assert_not_called()
            self.assertEqual((result["zero"],result["positive"],result["unresolved"]),(1,1,0))
            published=publish(s,1)
            self.assertEqual((published["new_zero"],published["new_positive"],published["usable"]),(1,1,4))
            self.assertEqual(publish(s,1),published)
            self.assertEqual(releases(s)[prior_day]["ref"],earlier)
            new=releases(s)[DAY]["ref"]
            self.assertNotEqual(new,old)
            self.assertEqual(read_auction(s,new,CODES[1])[0]["auction_amount_cny"],Decimal("7070"))
            self.assertIsNone(read_auction(s,old,CODES[1])[0]["auction_amount_cny"])
            self.assertEqual(reader.json(new)["previous"],old)
