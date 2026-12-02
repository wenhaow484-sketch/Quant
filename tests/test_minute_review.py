from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import pandas as pd

from quant_core.lake import json_new, parquet_new
from quant_core.market_month import file_reference
from quant_core.minute_catalog import connect
from quant_core.minute_review import index_review, record_parent, reviewed_rows, timeout_groups
from quant_core.minute_source import METHODS, parameters
from quant_core.published_experiments import PublicationReader


class MinuteReviewTests(unittest.TestCase):
    def test_scoped_recheck_and_stale_partition(self):
        day, code = "2025-03-03", "000001.SZ"
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = SimpleNamespace(state=root, data_root=root, warehouse=root)
            reader = PublicationReader(settings)

            def write_json(name, value):
                path = root / name
                json_new(path, value)
                return file_reference(settings, path)

            source = write_json("day.json", {"day": day})
            selected = {"day": day, "ref": source}
            with connect(settings, read_only=False) as db:
                db.execute(
                    "create table minute_partitions(trade_date date,manifest_path varchar,manifest_sha256 varchar)"
                )
                db.execute(
                    "insert into minute_partitions values (?,?,?)",
                    [day, source["path"], source["sha256"]],
                )
            self.assertEqual(timeout_groups(settings, reader, selected, "plain"), [])
            raw = root / "bars.parquet"

            def bar(symbol, date_text, clock, count):
                return dict(
                    symbol=symbol,
                    date=date_text.replace("-", ""),
                    datetime=date_text + " " + clock,
                    open=2.0,
                    high=2.0,
                    low=2.0,
                    close=2.0,
                    volume=count * 100,
                    amount=count * 200,
                    num_trades=count,
                )

            parquet_new(
                pd.DataFrame(
                    [
                        bar(code, day, "09:31:00", 0),
                        bar(code, day, "09:32:00", 1),
                        bar(code, "2025-03-04", "09:31:00", 2),
                        bar("000002.SZ", day, "09:31:00", 3),
                    ]
                ),
                raw,
            )
            method = METHODS["plain"]
            receipt = write_json(
                "receipt.json",
                dict(
                    method=method,
                    params=parameters(method, [code], day),
                    data=file_reference(settings, raw),
                ),
            )
            review = dict(security_id="test", quality_status="daily_price_difference", receipt=receipt)
            group = dict(day=day, adjustment="plain", reviews={code: review})
            report = dict(settlement={"sha256": "b" * 64}, partitions={day: source}, groups=[group])
            ref = write_json("report.json", report)
            index_review(settings, ref)
            index_review(settings, ref)
            self.assertEqual(timeout_groups(settings, reader, selected, "plain"), [group])
            self.assertEqual(timeout_groups(settings, reader, selected, "post"), [])
            rows = reviewed_rows(settings, reader, day, "plain", code, review)
            self.assertEqual(rows.has_trades.tolist(), [False, True])
            self.assertEqual(rows.num_trades.tolist(), [0, 1])
            with connect(settings, read_only=False) as db:
                self.assertEqual(
                    db.execute("select count(*) from minute_timeout_audits").fetchall(), [(1,)]
                )
                self.assertEqual(
                    db.execute(
                        "select distinct quality_status,price_source from minute_rechecked_bars"
                    ).fetchall(),
                    [("daily_price_difference", "供应商单股复查")],
                )
                child = write_json("opening_checked.json", {"inputs": {"opening_review": {"parent": source}}})
                db.execute("update minute_partitions set manifest_path=?, manifest_sha256=?", [child["path"], child["sha256"]])
                record_parent(settings, db, day, child, source)
            self.assertEqual(timeout_groups(settings, reader, {"day": day, "ref": child}, "plain"), [group])
            self.assertEqual(reviewed_rows(settings, reader, day, "plain", code, review).num_trades.tolist(), [0, 1])
            self.assertEqual(timeout_groups(settings, reader, selected, "plain"), [])
            with connect(settings, read_only=False) as db:
                db.execute("update minute_partitions set manifest_sha256='changed'")
            self.assertEqual(timeout_groups(settings, reader, selected, "plain"), [])
            self.assertTrue(reviewed_rows(settings, reader, day, "plain", code, review).empty)
            with self.assertRaisesRegex(ValueError, "source_changed"):
                index_review(settings, ref)


if __name__ == "__main__":
    unittest.main()
