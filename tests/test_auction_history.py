from contextlib import closing
from decimal import Decimal
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import duckdb
import pandas as pd

from quant_core.auction_reconciled import DaySelection, PUBLISHED_SCHEMA, priced_candidate
from quant_core.auction_named_review import CHANNEL, apply_observation, eligible, freeze_receipts, stage_day
from quant_core.auction_preview import Displayed
from quant_core.auction_reconciled import named_candidate
from quant_core.ifind_mcp_auction_rows import VOL, AMT
from quant_core.market_factor_store import write_object
from quant_core.market_month import file_reference
from quant_core.opening_auction import FIELDS, KIND
from quant_core.published_experiments import PublicationReader
from quant_core.opening_auction import catalog, read_auction, register_partitions, releases, stage_partition


def example():
    return DaySelection("2020-01-07",pd.DataFrame([dict(stock_code="000014.SZ",security_id="id1",
                        open=9.34,volume_shares=20000,amount_cny=200000,is_suspended=False,identity_warning=False)]))


def put(sel,channel,pair,digest):
    k="000014.SZ"
    sel.put(k,priced_candidate(sel.daily[k],pair,channel,digest,"2026-11-30T14:00:00Z"))


class HistoricalAuctions(unittest.TestCase):
    def test_arithmetic_match_is_insufficient_and_dedicated_zero_is_preserved(self):
        sel=example()
        put(sel,"smart_stock_picking",(4200,39228),"screen")
        row=sel.frame("x").iloc[0]
        self.assertEqual(row.status,"screen_only_unconfirmed")
        self.assertTrue(pd.isna(row.auction_volume_shares))
        sel.volume_confirmation("000014.SZ",4200,"dated_volume")
        self.assertEqual(sel.frame("x").iloc[0].confirmation_sha256,"dated_volume")
        put(sel,"stock_mcp_named",(0,0),"named")
        self.assertEqual(tuple(sel.frame("x").iloc[0][["status","auction_volume_shares"]]),("no_trade",0))

    def test_conflicting_exact_sources_and_suspension_stay_null(self):
        sel=example()
        put(sel,"stock_mcp_csv",(0,0),"csv")
        put(sel,"basic_data_service",(4200,39228),"dedicated")
        self.assertEqual(sel.frame("v").iloc[0].status,"source_conflict")
        stock=sel.daily["000014.SZ"]._replace(is_suspended=True,volume_shares=0,amount_cny=0)
        sel=DaySelection("2020-01-07",pd.DataFrame([stock._asdict()]))
        put(sel,"stock_mcp_named",(None,None),"empty")
        row=sel.frame("v").iloc[0]
        self.assertEqual(row.status,"suspended_missing_auction")
        self.assertTrue(pd.isna(row.auction_volume_shares))

    def test_confirmed_shares_use_unadjusted_price_even_with_rounded_screen_amount(self):
        sel=example()
        row=sel.daily["000014.SZ"]
        value=priced_candidate(row,(4200,39000),"smart_stock_picking","s","2026-11-30",volume_confirmed=True)
        self.assertEqual(value.values[1:3],(4200,Decimal("39228.00")))
        self.assertEqual(value.basis,"shares_times_unadjusted_open")

    def test_catalog_compare_and_swap_retains_both_versions(self):
        with TemporaryDirectory() as temp:
            root=Path(temp)
            s=SimpleNamespace(warehouse=root,raw=root/"raw",core=root/"core",reports=root/"reports",state=root/"state")
            s.state.mkdir()
            sel=example()
            put(sel,"stock_mcp_csv",(4200,39228),"csv")
            def stage(version):
                return stage_partition(s,sel.day,{},[],version,sel.frame(version),PUBLISHED_SCHEMA,set(sel.daily))
            first=stage("original")
            second=stage("revised")
            register_partitions(s,[(*first,None)])
            with self.assertRaises(ValueError):
                register_partitions(s,[(*second,"wrong")])
            self.assertEqual(releases(s)[sel.day]["version"],"original")
            register_partitions(s,[(*second,"original")])
            register_partitions(s,[(*second,"original")])
            with catalog(s) as db:
                self.assertEqual(db.execute("select version from auction_partition_history").fetchall(),[("original",)])
                self.assertEqual(db.execute("select version from opening_auction_daily").fetchone(),("revised",))
            self.assertEqual(read_auction(s,first[0],"000014.SZ")[0]["auction_amount_cny"],Decimal("39228"))

    def test_small_volume_review_bounds_include_one_and_ten_thousand(self):
        row = dict(status="screen_only_unconfirmed", screen_volume_as_reported=None)
        for shares, wanted in ((0,False),(1,True),(10000,True),(10001,False),(1.5,False),(None,False)):
            with self.subTest(shares=shares):
                self.assertEqual(eligible(dict(row,screen_volume_as_reported=shares)), wanted)
        self.assertFalse(eligible(dict(row,screen_volume_as_reported=10,status="traded")))

    def test_named_review_confirms_explicit_zero_and_preserves_conflicting_sources(self):
        original = dict(status="screen_volume_conflict", screen_volume_as_reported="4200", auction_volume_shares=None,
                        auction_amount_cny=None, screen_amount_as_reported="39228", screen_raw_sha256="screen")
        stock = example().daily["000014.SZ"]
        def candidate(shares, amount):
            pair = (Displayed(Decimal(shares),Decimal(1),"股"), Displayed(Decimal(amount),Decimal("0.01"),"元"))
            return named_candidate(stock,pair,CHANNEL,"review","2026-11-30T15:00:00Z")
        zero = candidate(0,0)
        row = dict(original)
        self.assertEqual(apply_observation(row,zero,[(0,"other")]), "corroborated_zero")
        self.assertEqual((row["status"],row["auction_volume_shares"],row["auction_amount_cny"]),("no_trade",0,0))
        self.assertEqual((row["screen_volume_as_reported"],row["raw_sha256"],row["confirmation_sha256"]),
                         ("4200","review","other"))
        with self.assertRaises(ValueError):
            apply_observation(row,zero,[])
        different = dict(original)
        self.assertEqual(apply_observation(different,candidate(4200,39228),[(0,"other")]), "competing_dedicated")
        self.assertIsNone(different["auction_volume_shares"])
        self.assertEqual(different["named_review_raw_sha256"],"review")
        blank = named_candidate(stock,(None,None),CHANNEL,"blank","2026-11-30T15:00:00Z")
        self.assertEqual(apply_observation(different,blank,[(0,"other")]), "blank")
        self.assertIsNone(different["auction_amount_cny"])
        other = dict(original,status="screen_only_unconfirmed")
        self.assertEqual(apply_observation(other,candidate(100,934),[]),"positive_revised")
        self.assertEqual((other["auction_volume_shares"],other["auction_amount_cny"]),(100,Decimal("934.00")))

    def test_pending_review_reads_both_receipts_then_versions_the_whole_day(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            s = SimpleNamespace(warehouse=root, raw=root/"raw", core=root/"core", state=root/"state", reports=root/"reports")
            s.state.mkdir()
            sel = example()
            code = "000014.SZ"
            d = sel.day
            stock = sel.daily[code]
            daily = pd.DataFrame([dict(stock._asdict(),trade_date=d)])
            daily_file = root/"daily.parquet"
            with duckdb.connect() as db:
                db.from_df(daily).to_parquet(str(daily_file))
            source = {"kind":"history","daily":file_reference(s,daily_file)}
            sel.volume_confirmation(code,0,"another")
            sel.screen[code] = (4200,39228)
            sel.screen_digest[code] = "screen"
            put(sel,"smart_stock_picking",(4200,39228),"screen")
            old, report = stage_partition(s,d,source,[],"old",sel.frame("old"),PUBLISHED_SCHEMA,{code},
                                          inherited_original=None,raw_numeric_pairs=1)
            register_partitions(s,[(old,report,None)])
            other = write_object(s,s.raw/"independent"/d,dict(provider="ifind_data_api",endpoint="date_sequence",
                           query={"codes":code,"startdate":d,"enddate":d,"functionpara":{"Fill":"Blank"},
                                  "indipara":[{"indicator":FIELDS[0]}]},
                           response={"errorcode":0,"tables":[{"thscode":code,"time":[d],
                                                               "table":{FIELDS[0]:[0]}}]}))
            table = (f"|证券代码|日期|{VOL}（单位：股）|{AMT}（单位：元）|\n|---|---|---|---|"
                     f"\n|{code}|{d}|0|0|")
            receipt = write_object(s,s.raw/"ifind_mcp"/KIND/d,dict(provider="ifind_stock_mcp",
                        endpoint="get_stock_performance",requested_day=d,query=code,
                        received_at=d+"T12:34:56Z",result={"content":[{"text":json.dumps({"code":1,"data":{"answer":table}})}]}))
            batch = write_object(s,root/"test",dict(day=d,packets=[dict(ref=receipt,asked=[code],returned=[code])]))
            contract = write_object(s,root/"test",dict(test=True))
            args = s,d,old,batch,[other],contract,root/"test"
            staged = stage_day(args)
            self.assertEqual(stage_day(args),staged)
            self.assertEqual(releases(s)[d]["ref"],old)
            self.assertIsNone(read_auction(s,old,code)[0]["auction_volume_shares"])
            new_row, = read_auction(s,staged["ref"],code)
            self.assertEqual((new_row["status"],new_row["named_review_outcome"],new_row["auction_volume_shares"]),
                             ("no_trade","corroborated_zero",0))
            self.assertEqual((new_row["confirmation_sha256"],new_row["named_review_raw_sha256"]),
                             (other["sha256"],receipt["sha256"]))
            self.assertEqual(new_row["screen_volume_as_reported"],"4200")

    def test_capture_snapshot_deduplicates_retries_and_counts_unanswered_keys(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            s = SimpleNamespace(warehouse=root,state=root/"state")
            s.state.mkdir()
            reader = PublicationReader(s)
            d = "2020-01-02"
            codes = ["000001.SZ","600000.SH"]
            target_file = root/"list.parquet"
            keys = pd.DataFrame([(d,c,1,500) for c in codes],columns=["day","code","tier","screen_shares"])
            with duckdb.connect() as db:
                db.from_df(keys).to_parquet(str(target_file))
            plan = dict(data=file_reference(s,target_file),target=2)
            plan_ref = write_object(s,root/"plans",plan)
            path = f"raw/ifind_mcp/{KIND}/{d}/sample.json"
            with closing(sqlite3.connect(s.state/"ifind_mcp_auction_screen_review.sqlite")) as db, db:
                db.executescript("""create table boundary(plan text); create table packets(id integer,day text,codes text,
                    tier integer,result text,path text,sha text); create table results(day text,code text,packet integer,kind text);""")
                db.execute("insert into boundary values(?)",(plan_ref["sha256"],))
                db.executemany("insert into packets values(?,?,?,?,?,?,?)",[
                    (1,d,",".join(codes),1,"network",None,None),
                    (2,d,",".join(codes),1,"ok",path,"sample")])
                db.execute("insert into results values(?,?,?,?)",(d,codes[0],2,"raw_zero"))
            progress=dict(answered=1,counts={"raw_zero":1},requests=2,phase="seller_day_expired",
                          started="2026-11-30T15:00:00+00:00",updated="2026-11-30T16:00:00+00:00",
                          cutoff="2026-12-01T00:00:00+08:00",observed_peak=2)
            _, frozen = freeze_receipts(s,root,progress,plan_ref,plan,reader)
            self.assertEqual((frozen["asked"],frozen["answered"]),(2,1))
            self.assertEqual(frozen["free_account_windows"]["earlier"],{"target":2,"answered":1})
            group, = reader.json(frozen["days"][d])["packets"]
            self.assertEqual(group["returned"],codes[:1])
