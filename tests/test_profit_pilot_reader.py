import tempfile
import unittest
from pathlib import Path

import duckdb

from quant_core.profit_pilot import merged_month
from quant_core.ml_finance_panel import FEATURE_NAMES


class LocalReader:
    def json(self, ref):
        return ref

    def file(self, ref):
        return Path(ref)


class PilotMonthReaderTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.con = duckdb.connect()
        self.addCleanup(self.con.close)
        self.base = Path(self.temp.name) / 'base.parquet'
        self.patch = Path(self.temp.name) / 'patch.parquet'
        names = ','.join(('NULL::DOUBLE' if f=='ep' else '0.0::DOUBLE')+' AS '+col for f,col in FEATURE_NAMES.items())
        self.con.execute("CREATE TABLE b AS SELECT code AS security_id,code AS stock_code,DATE '2021-01-04' AS trade_date,"
                         " true AS price_volume_valid,"+names+" FROM (VALUES ('B'),('A')) t(code)")
        self.con.execute('COPY b TO ?',[str(self.base)])
        self.con.execute("""CREATE TABLE d(ord BIGINT,security_id VARCHAR,stock_code VARCHAR,trade_date DATE,
            factor VARCHAR,old_value DOUBLE,new_value DOUBLE)""")
        self.con.execute("INSERT INTO d VALUES (0,'B','B','2021-01-04','ep',NULL,-.25)")

    def bind(self):
        self.con.execute('COPY d TO ?',[str(self.patch)])
        merged_month(self.con,LocalReader(),{'outputs':{'model_features':self.base}},
                     {'outputs':{'profit_factor_changes':self.patch}})

    def test_original_order_and_negative_profit(self):
        self.bind()
        self.assertEqual(self.con.execute('SELECT security_id,parent_earnings_yield_ttm FROM pilot_features ORDER BY ord').fetchall(),
                         [('B',-.25),('A',None)])

    def test_reject_patch_to_existing_zero(self):
        self.con.execute("UPDATE d SET factor='roa_ttm'")
        with self.assertRaises(ValueError):
            self.bind()

    def test_reject_wrong_identity(self):
        self.con.execute("UPDATE d SET security_id='A'")
        with self.assertRaises(ValueError):
            self.bind()

    def test_reject_duplicate(self):
        self.con.execute("INSERT INTO d SELECT * FROM d")
        with self.assertRaises(ValueError):
            self.bind()
