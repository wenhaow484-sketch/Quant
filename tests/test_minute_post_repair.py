"""Offline test of the isolated minute post supplement, including a synthetic SDK wire."""

from contextlib import redirect_stderr
from datetime import date, datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pandas as pd

from quant_core import minute_post_repair as repair, minute_review_api as api
from quant_core.config import load_settings
from quant_core.infra.artifacts import file_reference, json_new
from quant_core.infra.hashing import fingerprint
from quant_core.infra.parquet import parquet_new, read_pinned_parquet
from quant_core.infra.publication import PublicationReader, write_object
from quant_core.locking import LockHeldError, exclusive_file_lock
from quant_core.minute_catalog import index_day, partitions
from quant_core.minute_quality import CONTRACT, QUALITY_SHA
from quant_core.minute_source import DAILY_POST, METHODS, PRICE, batches, parameters, raw_folder, save_response
from quant_core.provider import ProviderError
from quant_core.request_control import MarketModulePolicy, RequestController
from scripts.minute_post_repair import main


class MinutePostRepairTests(unittest.TestCase):
    def setUp(self):
        self.sdk = self.enterContext(patch.object(repair, "MinuteProvider"))
        self.admission = self.enterContext(patch.object(repair, "minute_transfer_admission"))
        self.deadline = datetime.now(timezone.utc) + timedelta(hours=1)
        self.admission.return_value = dict(ready=True, until=self.deadline.isoformat())
        home = Path(self.enterContext(TemporaryDirectory()))
        config = home / "config.toml"
        config.write_text("[paths]\ndata_root=" + json.dumps(home.as_posix()) + "\nwarehouse='w'", encoding="utf8")
        s = self.settings = load_settings(config)
        s.state.mkdir(parents=True)
        self.reader = PublicationReader(s)
        self.folder = repair.job_folder(s, repair.START, repair.END, 512)
        day = repair.DAY
        codes = [f"{i:06d}.SZ" for i in range(1, 27)] + ["600000.SH", "600001.SH"]
        roster = pd.DataFrame(dict(stock_code=codes, security_id=["id-" + c for c in codes],
                                   trade_date=date.fromisoformat(day), is_suspended=[c in codes[1:4:2] for c in codes],
                                   identity_warning=False, volume_shares=240, amount_cny=2400., units_verified=True,
                                   open_post=10., close_post=10.))
        self.codes = batches(roster, 512)[0]
        self.halted = set(roster.loc[roster.is_suspended, "stock_code"])
        self.params = parameters(repair.METHOD, self.codes, day)
        key = fingerprint([repair.METHOD, self.params])
        self.enterContext(patch.object(repair, "REQUEST_KEY", key))
        source = dict(kind="history", daily=self._parquet("daily", roster))
        daily = self._parquet("daily_post", pd.DataFrame(dict(symbol=self.codes, date=day.replace("-", ""),
                                                            **dict.fromkeys(PRICE, 10.))))
        rec = write_object(s, s.raw, dict(method=DAILY_POST, params=parameters(DAILY_POST, self.codes, day),
                                         sdk_version="1.0.4", reader_sha256="b" * 64,
                                         wire=daily, data=daily, rows=len(self.codes)))
        inputs = dict(contract=CONTRACT, quality_sha256=QUALITY_SHA, day=day, source=source,
                      daily_post=[rec], failed=dict(post=self.codes, plain=[]))
        cov = roster[roster.stock_code.isin(self.codes)].assign(adjustment="post", status="request_failed",
                                                               request_failed=True, n=None)
        files = dict(coverage=self._parquet("coverage", cov), plain=daily,
                     post=self._parquet("post", roster[~roster.stock_code.isin(self.codes)]))
        prior = dict(inputs=inputs, files=files, version=fingerprint(inputs), trade_date=day, statistics={})
        parent = write_object(s, s.core, prior)
        self.enterContext(patch.object(repair, "PARENT_SHA", parent["sha256"]))
        index_day(s, parent, prior)
        plan = write_object(s, self.folder, dict(sources={"a": source}, days={day: "a"}, batch_size=512, methods=METHODS))
        json_new(self.folder / "plan.json", plan)
        self.checkpoint = self.folder / "days" / (day + ".json")
        json_new(self.checkpoint, dict(plan=plan, publication=parent, quality_sha256=QUALITY_SHA))
        json_new(self.folder / "attempts" / (key + ".json"),
                 [dict(category="network_or_timeout", response_body_bytes=0)] * 3)
        self.provider = self.sdk.return_value
        self.provider.__enter__.return_value = self.provider
        self.provider.meta = dict(sdk_version="1.0.4", gateway="https://pandadata.pandaaiquant.com",
                                  source_hashes={"readers/market_reader.py": "b" * 64})
        self.provider.transfer_metrics.return_value = []

    def _parquet(self, name, data):
        path = self.settings.core / (name + ".parquet")
        parquet_new(data, path)
        return file_reference(self.settings, path)

    def _wire(self, *, conflict=False, unknown=False):
        times = pd.date_range(repair.DAY + " 09:31", periods=120, freq="min").append(
            pd.date_range(repair.DAY + " 13:01", periods=120, freq="min"))
        frame = pd.DataFrame(dict(symbol=self.codes, active=[c not in self.halted for c in self.codes])).merge(
            pd.DataFrame(dict(datetime=times, date=times.strftime("%Y%m%d"), minute=times.strftime("%H%M%S"))),
            how="cross")
        frame["volume"] = frame.pop("active").astype(int)
        frame["amount"] = 10. * frame.volume
        frame["num_trades"] = frame.volume
        frame[PRICE] = 10.
        if conflict:
            frame.loc[0, "high"] = 10.01
        if unknown:
            frame.loc[0, "symbol"] = "600099.SH"
        body = self.reader.file(self._parquet("wire", frame)).read_bytes()
        info = dict(http_status=200, endpoint="/pandaData/multi/getStockMinPost")
        self.provider.fetch_wire.return_value = frame, body, info
        self.provider.last_metrics = dict(http_calls=1, response_body_bytes=len(body))

    def test_preview_and_abbreviated_flag_never_request_or_write(self):
        before = set(self.settings.warehouse.rglob("*"))
        result = repair.repair(self.settings)
        self.assertEqual((result["phase"], result["planned_business_calls"]), ("missing_receipt", 1))
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            main(["--wri"])
        self.assertEqual(before, set(self.settings.warehouse.rglob("*")))
        self.sdk.assert_not_called()
        self.admission.assert_not_called()

    def test_one_request_independent_verified_candidate_and_replay(self):
        self.assertEqual(repair.repair(self.settings, write=True, local_only=True)["phase"],
                         "local_receipt_required")
        self._wire()
        s = self.settings
        before = partitions(s, repair.DAY, repair.DAY), self.checkpoint.read_bytes(), set(s.raw.rglob("*"))
        result = repair.repair(s, write=True)
        self.assertEqual(result["phase"], "candidate_verified")
        self.assertFalse(result["official"])
        self.assertEqual(result["coverage"], dict(accepted=14, suspended_zero_bars=2))
        self.assertEqual(result["accepted_rows"], 3360)
        self.assertEqual(self.provider._control.admission_until, self.deadline.timestamp())
        self.assertEqual(self.provider.max_calls, 1)
        for flag in (False, True):
            again = repair.repair(s, write=flag)
            self.assertTrue(again["reused"])
            self.assertEqual(again["candidate"], result["candidate"])
        self.provider.fetch_wire.assert_called_once_with(METHODS["post"], self.params)
        self.admission.assert_called_once()
        self.assertEqual(before, (partitions(s, repair.DAY, repair.DAY), self.checkpoint.read_bytes(), set(s.raw.rglob("*"))))
        doc = self.reader.json(result["candidate"])
        prices = read_pinned_parquet(self.reader.file(doc["files"]["post"]))
        self.assertEqual(len(prices), 3360)
        self.assertTrue(prices.volume_shares.isna().all())
        self.assertTrue(prices.security_id.eq("id-" + prices.stock_code).all())

    def test_existing_raw_and_price_discrepancy_stay_isolated(self):
        self._wire(conflict=True)
        ref = save_response(self.settings, self.provider, repair.METHOD, self.params)
        result = repair.repair(self.settings, write=True)
        self.sdk.assert_not_called()
        self.assertEqual(result["receipt"], ref)
        self.assertEqual(result["phase"], "needs_review")
        self.assertEqual(result["coverage"]["daily_price_difference"], 1)
        self.assertEqual(result["accepted_rows"], 13 * 240)
        doc = self.reader.json(result["candidate"])
        cov = read_pinned_parquet(self.reader.file(doc["files"]["coverage"]))
        self.assertAlmostEqual(cov.price_error.max(), 0.01)
        self.assertEqual(set(cov.previous_status), {"request_failed"})

    def test_overlapping_response_blocks_duplicate_request(self):
        query = parameters(repair.METHOD, self.codes[:1], repair.DAY)
        json_new(raw_folder(self.settings, repair.METHOD, query) / "receipt.json", dict(params=query))
        with self.assertRaisesRegex(ValueError, "overlapping_receipt"):
            repair.repair(self.settings, write=True)
        self.sdk.assert_not_called()

    def test_unknown_member_rejected_and_original_wire_kept(self):
        self._wire(unknown=True)
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "unexpected_response_membership"):
                repair.repair(self.settings, write=True)
        self.provider.fetch_wire.assert_called_once()

    def test_history_and_close_locks_take_precedence(self):
        s = self.settings
        for lock in (self.folder / "supervisor.lock", s.state / (repair.KIND + ".lock"), s.state / "after_close.lock",
                     s.reports / "closing_update_v1" / "update.lock"):
            with self.subTest(lock=lock), exclusive_file_lock(lock), self.assertRaises(LockHeldError):
                repair.repair(s, write=True)
        self.sdk.assert_not_called()

    def test_closing_window_and_512_mib_reserve_block_before_login(self):
        self.admission.return_value = dict(ready=False)
        self.assertEqual(repair.repair(self.settings, write=True)["phase"], "waiting_for_close")
        self.admission.return_value = dict(ready=True, until=self.deadline.isoformat())
        policy = MarketModulePolicy(daily_budget_bytes=512 * 1024**2)
        self.assertTrue(RequestController(self.settings, account_policy=policy).market_request_fits_today("stock_minute"))
        with patch.object(repair, "RequestController",
                          side_effect=lambda *a, **kw: RequestController(*a, **kw, account_policy=policy)):
            self.assertEqual(repair.repair(self.settings, write=True)["phase"], "waiting_for_quota_or_window")
        self.sdk.assert_not_called()

    def test_failure_evidence_persists_without_retry(self):
        self.provider.fetch_wire.side_effect = ProviderError("network_or_timeout")
        with self.assertRaises(ProviderError):
            repair.repair(self.settings, write=True)
        self.provider.fetch_wire.assert_called_once()
        path, = (self.settings.reports / "minute_post_repair" / "attempts").glob("*.json")
        self.assertEqual(json.loads(path.read_bytes())["category"], "network_or_timeout")

    def test_guarded_entry_refuses_ambiguous_flags_without_io(self):
        for entry in (api.crosscheck,api.intraday):
            for flag in ("false","true",0,1,None):
                with self.assertRaisesRegex(ValueError,"boolean_required"):
                    entry(None,"","",write=flag)
        for options in (dict(write=1),dict(write=True,local_only="false")):
            with self.assertRaisesRegex(ValueError,"boolean_required"):
                api.repair(self.settings,**options)
        self.sdk.assert_not_called()

    def test_guarded_entry_rereads_after_timeout_without_second_request(self):
        self.provider.fetch_wire.side_effect = ProviderError("network_or_timeout")
        with self.assertRaises(ProviderError):
            api.repair(self.settings, write=True)
        for write in (False,True):
            row=api.repair(self.settings,write=write)
            self.assertEqual((row["phase"],row["planned_business_calls"]),("previous_attempt_unverified",0))
        self.provider.fetch_wire.assert_called_once()

    def test_guarded_entry_legacy_attempt_or_interrupted_intent_stops_before_login(self):
        root=self.settings.reports/"minute_post_repair"
        json_new(root/"intents"/"interrupted.json", {"request_key":repair.REQUEST_KEY})
        self.assertEqual(api.repair(self.settings,write=True)["phase"],"previous_attempt_unverified")
        self.sdk.assert_not_called()

    def test_guarded_entry_respects_legacy_timeout_before_it_had_an_intent(self):
        self.provider.fetch_wire.side_effect = ProviderError("network_or_timeout")
        with self.assertRaises(ProviderError):
            repair.repair(self.settings,write=True)
        self.assertEqual(api.repair(self.settings,write=True)["phase"],"previous_attempt_unverified")
        self.provider.fetch_wire.assert_called_once()

    def test_waiting_does_not_consume_a_future_request_and_success_is_reusable(self):
        with patch.object(repair,"minute_transfer_admission",return_value=dict(ready=False)):
            self.assertEqual(api.repair(self.settings,write=True)["phase"],"waiting_for_close")
        self.sdk.assert_not_called()
        self._wire()
        first=api.repair(self.settings, write=True)
        self.assertEqual(first["phase"],"candidate_verified")
        again=api.repair(self.settings,write=True)
        self.assertEqual(first["receipt"],again["receipt"])
        self.provider.fetch_wire.assert_called_once()

    def test_revised_parent_does_not_trigger_request(self):
        with patch.object(repair, "PARENT_SHA", "c" * 64), self.assertRaisesRegex(ValueError, "parent_changed"):
            repair.repair(self.settings, write=True)
        self.sdk.assert_not_called()

    def test_reader_change_prevents_business_call(self):
        self.provider.meta["source_hashes"]["readers/market_reader.py"] = "c" * 64
        with self.assertRaisesRegex(ValueError, "reader_changed"):
            repair.repair(self.settings, write=True)
        self.provider.fetch_wire.assert_not_called()
