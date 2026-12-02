from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import duckdb
import pandas as pd

from quant_core.lake import json_new, parquet_new
from quant_core.market_month import file_reference
from quant_core.minute_catalog import DERIVED, DERIVED_LABEL, bars, connect, derived_partitions, index_derived
from quant_core.minute_derived import _output_query


class DerivedMinuteTests(unittest.TestCase):
    def test_one_bar_can_have_independent_price_flags_and_exact_decimal_bounds(self):
        with duckdb.connect() as db:
            db.execute("""create temp table factors as select 'id' security_id, '000001.SZ' stock_code,
                1234560::bigint sf, 1000::bigint x_open,1050::bigint x_high,976::bigint x_low,1025::bigint x_close,
                123456::bigint t_open,129629::bigint t_high,120493::bigint t_low,126542::bigint t_close""")
            db.execute("""create temp table ordinary as select 'id' security_id,'000001.SZ' stock_code,
                date '2025-03-03' trade_date,timestamp '2025-03-03 09:31:00' bar_time,'1m' frequency,
                1000::bigint c_open,1002::bigint c_high,995::bigint c_low,1001::bigint c_close""")
            cursor = db.execute(_output_query("test-version"))
            record = dict(zip((x[0] for x in cursor.description),cursor.fetchone()))
            self.assertEqual(record["price_source"],DERIVED_LABEL)
            self.assertEqual([record[k+"_is_unique"] for k in ("open","high","low","close")],
                             [True,True,False,False])
            self.assertEqual(str(record["open"]), "12.3456")
            self.assertEqual([str(record[k]) for k in ("low_lower","low","low_upper")],
                             ["12.2838","12.2839","12.2839"])
            self.assertEqual([str(record[k]) for k in ("close_lower","close","close_upper")],
                             ["12.3579","12.3579","12.3580"])

    def test_registration_is_repeatable_and_stale_source_is_not_served(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            settings=SimpleNamespace(state=root,data_root=root,warehouse=root)
            day=date(2025,3,3)
            source={"path":"official.json","sha256":"a"*64}
            with connect(settings,read_only=False) as db:
                db.execute("create table minute_partitions(trade_date date, manifest_path varchar,manifest_sha256 varchar)")
                db.execute("insert into minute_partitions values(?,?,?)",[day,source["path"],source["sha256"]])
            self.assertEqual(derived_partitions(settings,day,day),[])
            path=root/"example.parquet"
            parquet_new(pd.DataFrame([dict(trade_date=day,version="derived",security_id="x",stock_code="000001.SZ",
                 bar_time=datetime(2025,3,3,9,31),price_source=DERIVED_LABEL)]),path)
            manifest=dict(trade_date=day.isoformat(),version="derived",inputs={"source":source},
                          files={DERIVED:file_reference(settings,path)})
            note=root/"derived.json"
            json_new(note,manifest)
            ref=file_reference(settings,note)
            index_derived(settings,ref,manifest)
            index_derived(settings,ref,manifest)
            self.assertEqual(len(bars(settings,day,day,DERIVED,symbol="000001.SZ")),1)
            with connect(settings,read_only=False) as db:
                self.assertEqual(db.execute("select count(*) from minute_post_derived").fetchone(),(1,))
                db.execute("update minute_partitions set manifest_sha256='new'")
                self.assertEqual(db.execute("select count(*) from minute_post_derived").fetchone(),(0,))
            self.assertEqual(bars(settings,day,day,DERIVED),[])
            with self.assertRaisesRegex(ValueError,"source_changed"):
                index_derived(settings,ref,manifest)
