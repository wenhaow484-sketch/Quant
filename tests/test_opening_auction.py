import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd

from quant_core.ifind_auction_job import Budget, Client, ServiceError, cached_batches, job_path, run, window_start
from quant_core.lake import json_new
from quant_core.market_factor_store import write_object
from quant_core.opening_auction import (
    AMOUNT, VOLUME, catalog, observation, publish_day, raw_pointer, read_auction, releases, request_body, unpack,
)
from quant_core.published_experiments import PublicationReader


class AuctionTest(unittest.TestCase):
    def test_price_and_missingness(self):
        d = SimpleNamespace(open=20.9, volume_shares=100000, amount_cny=2500000,
                            is_suspended=False, identity_warning=False)
        p,q,a,b,status = observation(d, (15900,332310))
        self.assertEqual((p,q,a,status), (Decimal("20.90"),15900,332310,"traded"))
        self.assertEqual(observation(d, (0,0))[:3], (None,0,0))
        self.assertEqual(observation(d, None)[-1], "missing_security")
        self.assertEqual(observation(d,(None,0))[-1], "missing_value")
        self.assertEqual(observation(d,(1,0))[-1], "invalid_pair")
        self.assertEqual(observation(d,(100,2000))[-1], "daily_price_conflict")
        self.assertEqual(observation(d,(100001,2000000))[-1], "daily_turnover_conflict")
        self.assertEqual(window_start(date(2028,2,29)),date(2023,2,28))

    def test_scope_and_partial_request(self):
        b = dict(errorcode=0, tables=[dict(thscode="000001.SZ",table={VOLUME:[5],AMOUNT:[20]})])
        self.assertEqual(unpack(b, ["000001.SZ","600000.SH"]),{"000001.SZ":(5,20)})
        with self.assertRaises(ValueError): unpack(b, ["600000.SH"])
        with self.assertRaises(ValueError): unpack(b|{"tables":b["tables"]*2},["000001.SZ"])

    def test_quota_receipts_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = SimpleNamespace(warehouse=root, raw=root/"raw", reports=root/"reports")
            reader = PublicationReader(settings)
            client = Mock()
            client.basic_remaining.return_value = 8
            code = "000001.SZ"
            day = "2025-02-05"
            client.request.return_value = dict(errorcode=0, dataVol=2, tables=[
                dict(thscode=code, table={VOLUME: [3], AMOUNT: [9]})])
            budget = Budget(settings, reader, client)
            budget.sync(date.fromisoformat(day))
            ref = budget.fetch(day, [code])
            self.assertEqual((budget.available, budget.used), (6, 2))
            # Reconstruct a crash just after saving the receipt but before finalizing the ledger.
            ledger, = budget.ledger.glob("*.json")
            entry = json.loads(ledger.read_bytes())
            entry.update(state="reserved", cells=5)
            ledger.write_text(json.dumps(entry), encoding="utf-8")
            resumed = Budget(settings, reader, client)
            resumed.sync(date.fromisoformat(day))
            self.assertEqual(resumed.used, 2)
            self.assertEqual(json.loads(ledger.read_bytes())["state"], "received")
            self.assertEqual(cached_batches(settings, reader, day, {code}), ([ref], {code}))
            client.request.side_effect = ServiceError("monthly_quota")
            with self.assertRaises(ServiceError):
                resumed.fetch("2025-02-06", [code])
            self.assertEqual(resumed.used, 2)

    def test_monthly_error_and_recovery_without_a_second_request(self):
        client = Client()
        with client.http:
            response = Mock(status_code=200)
            response.json.return_value = {"errorcode": -4318, "errmsg": ""}
            client.http.post = Mock(return_value=response)
            with self.assertRaises(ServiceError) as problem:
                client.post("basic_data_service", {}, {})
            self.assertEqual(problem.exception.category, "monthly_quota")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s = SimpleNamespace(reports=root/"reports", state=root/"state")
            folder = job_path(s)
            folder.mkdir(parents=True)
            stamp = datetime.now(timezone.utc).isoformat()
            previous = dict(phase="interrupted", day="2025-02-05", updated_at=stamp, code=-4318)
            (folder/"run.json").write_text(json.dumps(previous), encoding="utf-8")
            state = run(s)
            self.assertEqual((state["phase"], state["day"]), ("waiting_quota", previous["day"]))
            self.assertEqual(datetime.fromisoformat(state["resume_at"]).day, 1)

    def test_versioned_publish_and_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s = SimpleNamespace(warehouse=root,raw=root/"raw",core=root/"core",reports=root/"reports",state=root/"state")
            s.state.mkdir()
            codes=["000001.SZ","600000.SH"]
            universe=pd.DataFrame([dict(stock_code=c,security_id=c,open=2.5,is_suspended=False,
                                   identity_warning=False,volume_shares=1000,amount_cny=3000) for c in codes])
            for day in ("2025-01-02","2025-02-05","2025-02-06"):
                body=request_body(day,codes); pointer=raw_pointer(s,day,body)
                record=dict(endpoint="basic_data_service",query=body,received_at=day+"T08:00:00+00:00",
                            result=dict(errorcode=0,tables=[dict(thscode=codes[0],table={VOLUME:[100],AMOUNT:[250]})]))
                ref=write_object(s,pointer.parent/"receipts",record);json_new(pointer,ref)
                refs,seen=cached_batches(s,PublicationReader(s),day,set(codes))
                self.assertEqual((refs,seen),([ref],set(codes)))
                publish_day(s,day,{},universe,refs)
                publish_day(s,day,{},universe,refs)
            entries=releases(s)
            self.assertEqual(len(entries),3)
            rows=read_auction(s,entries[day]["ref"],None,20)
            self.assertEqual([r["status"] for r in rows],["traded","missing_security"])
            with catalog(s) as db:
                self.assertEqual(db.execute("select count(*),sum(auction_volume_shares) from opening_auction_daily").fetchone(),(6,300))

    def test_large_price_after_many_small_prices(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            s = SimpleNamespace(warehouse=root, raw=root/"raw", core=root/"core",
                                reports=root/"reports", state=root/"state")
            s.state.mkdir()
            codes = [f"{i:06}.SZ" for i in range(1002)]
            daily = pd.DataFrame(dict(stock_code=codes, security_id=codes, open=[2.50]*1001 + [1600.25],
                                      is_suspended=False, identity_warning=False,
                                      volume_shares=10_000, amount_cny=5_000_000))
            day = "2025-02-05"
            body = request_body(day, codes)
            report = dict(endpoint="basic_data_service", query=body, received_at=day+"T08:00:00Z",
                          result=dict(errorcode=0, tables=[
                              dict(thscode=code, table={VOLUME: [100], AMOUNT: [open_price*100]})
                              for code, open_price in zip(codes, daily.open)]))
            ref = write_object(s, raw_pointer(s, day, body).parent/"receipts", report)
            publish_day(s, day, {}, daily, [ref])
            result, = read_auction(s, releases(s)[day]["ref"], codes[-1])
            self.assertEqual(result["auction_price"], Decimal("1600.25"))
            self.assertEqual(result["auction_amount_cny"], Decimal("160025.00"))


if __name__=="__main__":
    unittest.main()
