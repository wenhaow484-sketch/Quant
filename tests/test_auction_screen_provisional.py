import unittest

import duckdb

from quant_core.opening_auction import with_screen_quotes


class ProvisionalAuctionTest(unittest.TestCase):
    def test_dedicated_zero_supersedes_quote_and_unrelated_identity_stays_unknown(self):
        with duckdb.connect() as db:
            db.execute("""create table base(trade_date date,stock_code varchar,security_id varchar,
                status varchar,auction_price decimal(18,4),auction_volume_shares bigint,auction_amount_cny decimal(24,2),
                price_basis varchar,amount_basis varchar,source_channel varchar,raw_sha256 varchar,
                screen_raw_sha256 varchar,screen_volume_as_reported varchar)""")
            db.execute("""insert into base select date '2025-05-14',code,'stable','screen_only_unconfirmed',
                null,null,null,null,null,'smart_stock_picking','raw','raw','100' from
                (values ('000001.SZ'),('000002.SZ'),('000003.SZ'),('000004.SZ')) t(code)""")
            db.execute("""create table quotes as select trade_date,stock_code,security_id,
                status original_status,screen_raw_sha256,100::bigint shares,10.00::decimal(18,4) price,
                1000.00::decimal(24,2) cash,true amount_differs from base where stock_code!='000004.SZ'""")
            db.execute("update base set security_id='reassigned' where stock_code='000003.SZ'")
            db.execute("update quotes set shares=0,price=null,cash=0 where stock_code='000002.SZ'")
            db.execute("update base set screen_volume_as_reported='0' where stock_code='000002.SZ'")
            db.execute("create view public_quotes as "+with_screen_quotes("select * from base",
                        "select * from quotes","supplement"))
            rows=db.execute("""select status,auction_volume_shares,auction_amount_cny,verification_status
                from public_quotes order by stock_code""").fetchall()
            self.assertEqual(rows,[("screen_provisional",100,1000,"screen_unverified"),
                                   ("screen_provisional",0,0,"screen_unverified"),
                                   ("screen_only_unconfirmed",None,None,"unavailable"),
                                   ("screen_only_unconfirmed",None,None,"unavailable")])
            db.execute("""update base set status='no_trade',auction_volume_shares=0,auction_amount_cny=0,
                raw_sha256='confirmed',source_channel='date_sequence' where stock_code='000001.SZ'""")
            self.assertEqual(db.execute("""select status,auction_volume_shares,verification_status,
                screen_publication_sha256 from public_quotes where stock_code='000001.SZ'""").fetchone(),
                ("no_trade",0,"verified",None))
