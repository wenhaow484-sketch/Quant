from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import pandas as pd

import test_minute_crosscheck as fixture
from quant_core import minute_intraday as check, minute_intraday_run as job, minute_intraday_store as store
from quant_core.ifind_auction_job import CHINA, ServiceError
from quant_core.infra.locking import exclusive_file_lock
from quant_core.infra.publication import PublicationReader, write_object

CODE, DAY = fixture.CODE, fixture.DAY
VERSION, DIGEST = "a" * 64, "b" * 64
DAYS = [DAY, "2020-09-21", "2020-09-22"]


def sample(day=DAY):
    grid = check.session(day)
    prices = {k: 10 for k in check.PRICE}
    bars = pd.DataFrame(dict(symbol=CODE, date=grid.strftime("%Y%m%d"), minute=grid.strftime("%H%M%S"),
                             datetime=grid.strftime("%Y-%m-%d %H:%M:%S"), volume=100, amount=1000,
                             num_trades=5, **prices))
    item = dict(day=day, stock_code=CODE, security_id=CODE, level="previous_daily", previous_review=False,
                category="leading_empty_quotes", plain_trades=1200, raw_shares=24000, raw_amount_cny=240000,
                ifind_quote=dict(volume=24000, amt=240000, **prices))
    table = dict(thscode=CODE, time=grid.strftime("%Y-%m-%d %H:%M").tolist(), table=bars[list(check.FIELDS)].to_dict("list"))
    return item, bars, table


def payload(day=DAY):
    return dict(errorcode=0, tables=[sample(day)[2]], dataVol=check.CELLS)


class Comparisons(unittest.TestCase):
    def test_ordered_clock_missing_code_empty_minutes_and_prices(self):
        item, bars, table = sample()
        self.assertEqual(check.compare(item, bars, None, {})["reason"], "missing_ifind_security")
        for kind in ("time", "columns", "price", "amount", "fractional_volume", "empty"):
            other = deepcopy(table)
            if kind == "time":
                other["time"][1] = other["time"][0]
            elif kind == "columns":
                other["table"]["amount"].pop()
            elif kind == "price":
                other["table"]["open"][1] = 11
            elif kind == "amount":
                other["table"]["amount"][1] = 10.001
            elif kind == "fractional_volume":
                other["table"]["volume"][1] = 1.2
            else:
                other["table"].update(volume=[0] * 240, amount=[0] * 240)
            with self.subTest(kind=kind):
                self.assertEqual(check.compare(item, bars, other, {})["status"], "not_comparable")
        with self.assertRaises(ValueError):
            check.compare(item, bars[::-1], table, {})

    def test_early_display_only_keeps_original_and_exact_difference(self):
        item, bars, table = sample()
        item.update(plain_trades=1195, raw_shares=23900, raw_amount_cny=239000)
        item["ifind_quote"].update(volume=23900, amt=239000)
        bars.loc[0, ["volume", "amount", "num_trades"]] = 0
        for k in ("volume", "amount"):
            table["table"][k][0] = 0
        for k in check.PRICE:
            table["table"][k][0] = None
        result = check.compare(item, bars, table, {})
        self.assertEqual(result["status"], "same_label_daily_reconciled")
        self.assertEqual(result["leading_display_differences"], 1)
        self.assertEqual(result["differences"][0]["panda"]["open"], 10)
        self.assertIsNone(result["differences"][0]["ifind"]["open"])
        self.assertFalse(result["research_ready"])
        self.assertTrue(result["original_status_unchanged"])

    def test_auction_is_a_hypothesis_never_added_back(self):
        item, bars, table = sample()
        table["table"]["volume"][0] = 50
        table["table"]["amount"][0] = 500
        result = check.compare(item, bars, table, dict(status="traded", shares=50))
        self.assertEqual(result["status"], "opening_scope_difference")
        self.assertEqual(result["opening"]["state"], "both_volume_gaps_equal_auction")
        self.assertFalse(result["opening"]["aligned_by_adjustment"])
        self.assertEqual(result["ifind_observed_day"]["volume"], 23950)
        self.assertFalse(result["matched_same_labels"])
        self.assertFalse(check.compare(item, bars, table, {})["comparable"])
        table["table"]["volume"][1] = 150
        self.assertFalse(check.compare(item, bars, table, dict(status="traded", shares=50))["comparable"])

    def test_final_bar_shortfall_requires_independent_exact_evidence_and_stays_quarantined(self):
        item, bars, table = sample()
        post = bars.copy()
        bars.loc[239, ["volume", "amount", "num_trades"]] = 0
        bars.loc[239, check.PRICE] = 9
        impact = dict(count_difference_minutes=1, amount_difference_minutes=1, first_count_or_amount_difference=dict(
            bar_time=DAY + " 15:00:00", post=dict(amount=1000, num_trades=5)))
        item.update(category="close_difference", plain_trades=1195, post_trades=1200, ifind_daily_trades=1200,
                    raw_shares=23900, raw_amount_cny=239000, two_daily_sources_equal=True,
                    close_impact=impact, daily_minus_raw_cents=100000)
        result = check.compare(item, bars, table, {}, post=post)
        self.assertEqual(result["status"], "close_quarantined")
        self.assertEqual(result["close_review"]["evidence"], "exact_final_bar_shortfall")
        self.assertEqual(result["possible_missing_panda_times"], [DAY + " 15:00"])
        self.assertEqual(result["close_window"][0]["time"], DAY + " 14:57")
        self.assertEqual(result["close_window"][-1]["ifind_minus_panda_cents"], 100000)
        post.loc[119, ["num_trades", "amount"]] = [6, 1100]
        post.loc[120, ["num_trades", "amount"]] = [4, 900]
        impact.update(count_difference_minutes=3, amount_difference_minutes=3)
        lunch = check.compare(item, bars, table, {}, post=post)["close_review"]
        self.assertTrue(lunch["offsetting_lunch_differences"])
        self.assertEqual(lunch["evidence"], "exact_final_bar_shortfall")
        self.assertEqual(lunch["post_activity_differences"][1]["post_minus_plain_count"], -1)
        table["table"]["amount"][-1] -= .01
        weaker = check.compare(item, bars, table, {}, post=post)
        self.assertEqual(weaker["close_review"]["evidence"], "possible_missing_or_shifted_activity")
        self.assertFalse(weaker["research_ready"])

    def test_cumulative_amount_rule_and_unmatched_activity(self):
        self.assertEqual(check._amount_rule([100, 100], [160, 40]), "cumulative_truncated_yuan")
        self.assertEqual(check._amount_rule([200, 0], [151, 49]), "cumulative_nearest_yuan")
        self.assertEqual(check._amount_rule([100, 100], [200, 0]), "different")
        self.assertEqual(check._amount_rule([101, 100], [100, 101]), "different")
        item, bars, table = sample()
        table["table"]["amount"][1] += .51
        self.assertEqual(check.compare(item, bars, table, {})["status"], "disputed")
        table["table"]["open"] = table["table"]["high"] = [11] * 239 + [10]
        self.assertFalse(check.compare(item, bars, table, {})["comparable"])

    def test_last_display_and_traded_close_both_survive_the_comparison(self):
        item, bars, table = sample()
        bars.loc[239, ["num_trades", "amount", "volume"]] = 0
        bars.loc[239, check.PRICE] = 9
        table["table"] = bars[list(check.FIELDS)].to_dict("list")
        item.update(category="close_difference", level="last_trade_differs_from_display",
                    plain_trades=1195, post_trades=1195, raw_shares=23900, raw_amount_cny=239000,
                    daily_minus_raw_cents=0, close_impact=dict(traded_close=10, count_difference_minutes=0,
                                                              amount_difference_minutes=0))
        item["ifind_quote"].update(close=9, low=9, volume=23900, amt=239000)
        result = check.compare(item, bars, table, {}, post=bars)
        self.assertEqual(result["close_review"]["evidence"], "both_last_trades_differ_from_display")
        self.assertEqual(result["status"], "close_quarantined")
        self.assertEqual(result["possible_missing_panda_times"], [])
        self.assertFalse(result["matched_same_labels"])

    def test_units_scope_query_and_metadata(self):
        request = check.task(DAY, [CODE])
        self.assertEqual(request["upper"], 1440)
        for codes in ([], [CODE, CODE], ["000001.Unexpected"], [f"{i:06d}.SZ" for i in range(1, 102)]):
            with self.assertRaises(ValueError):
                check.task(DAY, codes)
        for kind in ("day", "symbol", "duplicate", "unit", "billing", "timestamp"):
            reply = dict(endpoint=check.ENDPOINT, observed_at="2021-01-01T12:00:00+08:00",
                         result=payload(), query=deepcopy(request["query"]))
            raw = reply["result"]
            if kind == "day":
                reply["query"]["starttime"] = "2020-09-17 09:31:00"
            elif kind == "symbol":
                raw["tables"][0]["thscode"] = "000002.SZ"
            elif kind == "duplicate":
                raw["tables"] *= 2
            elif kind == "unit":
                raw["datatype"] = [dict(itemid=k, unit="手" if k == "volume" else "元") for k in check.FIELDS]
            elif kind == "timestamp":
                reply["observed_at"] = DAY + "T12:00:00+08:00"
            else:
                raw.update(dataVol=1441)
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                check.tables(reply, request)


class Session(fixture.FakeSession):
    def post(self, url, **kwargs):
        if not url.endswith("/" + check.ENDPOINT):
            return super().post(url, **kwargs)
        self.calls.append(check.ENDPOINT)
        if self.fail:
            raise ServiceError(self.fail)
        body = kwargs["json"]
        day = body["starttime"][:10]
        if body != check.task(day, [CODE])["query"]:
            raise AssertionError("only pre-approved request fields may leave the process")
        raw = payload(day)
        if self.mutate:
            self.mutate(raw)
        return SimpleNamespace(status_code=200, json=lambda: raw)


class Runner(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        self.s = SimpleNamespace(warehouse=root, reports=root / "reports", state=root / "state")
        self.fake = Session()
        self.prior = []
        stack.enter_context(patch.dict(os.environ, {"ifind_api_access_token": "synthetic-token",
                                                   "ifind_api_refresh_token": "synthetic-refresh"}))
        self.client = stack.enter_context(patch("quant_core.ifind_auction_job.new_guarded_session",
                                                return_value=self.fake))
        for mod in ("minute_intraday_run", "minute_crosscheck_run", "ths_history_budget", "ths_index_job"):
            stack.enter_context(patch("quant_core." + mod + ".datetime", fixture.Clock))
        self.gate = stack.enter_context(patch.object(job.ths_history, "admission",
             return_value=dict(ready=True, day="2026-12-15", pending=[])))
        stack.enter_context(patch.object(job.ths_history, "_reserves",
                                         return_value=dict(auction=30, basic=100, market=80)))
        stack.enter_context(patch.object(store, "load", side_effect=self.source))
        stack.enter_context(patch.object(store, "confirm", side_effect=lambda s, d: d["reader"].confirm_unchanged()))
        stack.enter_context(patch.object(store.minute_opening, "raw_stocks", side_effect=self.raw))
        self.manifests = {d: dict(source=write_object(self.s, root / "original", dict(day=d))) for d in DAYS}

    @staticmethod
    def raw(db, reader, manifest, adjustment, codes):
        return {CODE: (manifest, sample(manifest["day"])[1])}

    def source(self, *args):
        active = {}
        for d in self.manifests:
            row = sample(d)[0] | dict(conflict_day=self.manifests[d]["source"])
            active[d, CODE] = row, dict(day=d)
        return dict(reader=PublicationReader(self.s), manifest=dict(sha256=DIGEST), version=VERSION,
                    source=dict(report=dict(through=DAYS[-1])), prior=self.prior, scope={}, active=active,
                    tasks=[check.task(d, [CODE]) for d in DAYS], auctions={}, days=self.manifests)

    def execute(self, **kwargs):
        return job.run(self.s, VERSION, DIGEST, write=True, **kwargs)

    def verify(self, run):
        return job.verify(self.s, VERSION, DIGEST, run["receipt"]["sha256"])

    def test_preflight_and_pilot_preserved_after_explicit_date_or_broad_selection(self):
        out = job.run(self.s, VERSION, DIGEST, max_days=80)
        self.assertEqual(out["scheduled_upper"]["cells"], 1440)
        self.assertEqual(out["work_remaining_before_run"]["cells"], 4320)
        self.assertFalse(self.s.reports.exists())
        self.assertFalse(self.s.state.exists())
        self.assertEqual(self.execute(day=DAYS[2])["reason"], "required_pilot_first")
        self.assertEqual(self.execute(max_cells=1439)["reason"], "call_or_cell_limit")
        self.assertEqual(self.execute(max_http=3)["reason"], "call_or_cell_limit")
        for kwargs in (dict(max_days=81), dict(max_cells=672001), dict(max_seconds=601), dict(max_calls=0)):
            with self.assertRaises(ValueError):
                self.execute(**kwargs)
        self.gate.return_value.update(day=None, ready=False)
        self.assertEqual(self.execute()["reason"], "daily_pending")
        with patch.object(fixture.Clock, "current", datetime(2026, 12, 16, 20, 22, tzinfo=CHINA)):
            self.assertEqual(self.execute()["reason"], "scheduled_update_due")
        with exclusive_file_lock(self.s.state / "minute_crosscheck.lock"), self.assertRaises(RuntimeError):
            self.execute()
        self.client.assert_not_called()

    def test_two_separate_pilots_budget_resume_and_old_readback(self):
        self.fake.expired = True
        out = self.execute(max_days=3)
        self.assertEqual(out["status"], "checkpoint")
        self.assertEqual(out["actual"]["http_calls"], 4)
        self.assertEqual(out["actual"]["calls"], 1)
        self.assertEqual(out["actual"]["last_preflight"]["market"]["reserve"], 20080)
        self.assertEqual(out["actual"]["charged_or_reserved"]["market"], 1440)
        self.assertEqual(out["selected_days"], [DAY])
        self.assertEqual(self.execute(day=DAY)["selected_days"], [])
        self.assertEqual(self.execute(max_days=3)["selected_days"], [DAYS[1]])
        done = self.execute(max_days=3)
        self.assertTrue(done["complete"])
        self.assertEqual(done["summary"]["new"]["matching_sessions"], 3)
        self.assertTrue(self.verify(done)["complete"])
        self.assertEqual(self.verify(out)["remaining_days"], 2)
        self.assertEqual(self.execute()["status"], "processed")
        self.assertEqual(self.fake.calls.count(check.ENDPOINT), 3)
        self.assertNotIn("synthetic", json.dumps(done))
        self.assertNotIn("tables", json.dumps(done))

    def test_pilot_without_comparable_data_never_expands_even_with_old_matches(self):
        day = "2020-09-17"
        t = check.task(day, [CODE])
        self.manifests[day] = dict(source=write_object(self.s, self.s.warehouse / "original", dict(day=day)))
        self.prior = [(t, write_object(self.s, self.s.warehouse / "archive", dict(endpoint=check.ENDPOINT,
                        query=t["query"], observed_at="2021-01-01T10:00:00+00:00", result=payload(day))))]
        self.fake.mutate = lambda r: r["tables"][0]["time"].pop()
        out = self.execute(max_days=3)
        self.assertEqual(out["summary"]["prior"]["comparable"], 1)
        self.assertEqual(out["summary"]["new"]["not_comparable"], 1)
        self.assertEqual(out["reason"], "pilot_not_comparable")
        self.assertEqual(self.execute(day=DAYS[1])["reason"], "pilot_not_comparable")
        self.assertEqual(self.verify(out)["status"], "verified")
        self.assertEqual(self.fake.calls, ["get_data_volume", check.ENDPOINT])

    def test_interruption_and_expired_business_call_never_retried(self):
        self.fake.fail = "authentication"
        out = self.execute()
        self.assertEqual(out["actual"]["unknown_billing_calls"], 1)
        self.assertEqual(out["unconfirmed"], [DAY])
        self.assertEqual(self.execute()["reason"], "unconfirmed_attempt")
        self.assertEqual(self.fake.calls, ["get_data_volume", check.ENDPOINT])

    def test_quota_reserve_and_overrun_stop_before_next_request(self):
        self.fake.limit = 100
        self.assertEqual(self.execute()["reason"], "quota_reserve")
        self.assertEqual(self.fake.calls, ["get_data_volume"])
        self.fake.limit = 100000
        self.fake.mutate = lambda r: r.update(dataVol=1441)
        out = self.execute()
        self.assertEqual(out["status"], "blocked")
        self.assertTrue(out["actual"]["upper_bound_exceeded"])
        with self.assertRaises(ValueError):
            self.execute()
        self.assertEqual(self.fake.calls.count(check.ENDPOINT), 1)

    def test_proof_change_stops_verify_and_does_not_trigger_new_request(self):
        out = self.execute()
        reader = PublicationReader(self.s)
        proof = reader.file(reader.json(out["receipt"])["links"][0]["evidence"])
        proof.write_text("{}")
        with self.assertRaises(ValueError):
            self.verify(out)
        with self.assertRaises((ValueError, KeyError)):
            self.execute()
        self.assertEqual(self.fake.calls.count(check.ENDPOINT), 1)

    def test_cli_disallows_abbreviated_write_and_invalid_readback(self):
        script = Path(__file__).resolve().parents[1] / "scripts/minute_intraday.py"
        for args in (["run"], ["run", "--wri"], ["plan", "--write"], ["verify"], ["verify", "--write"]):
            result = subprocess.run([sys.executable, "-B", str(script), *args, "--version", VERSION,
                                     "--manifest-sha256", DIGEST], capture_output=True)
            self.assertEqual(result.returncode, 2, result.stderr)
