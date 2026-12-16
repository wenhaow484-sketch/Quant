"""只使用临时盘后日线与合成 SDK 返回。真实认证和请求均不允许。"""

from datetime import datetime
import json
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import pandas as pd

from quant_core import premarket_state as state, premarket_state_capture as capture
from quant_core.config import PROJECT_ROOT, load_settings
from quant_core.infra.artifacts import file_reference, json_new
from quant_core.infra.locking import LockHeldError, exclusive_file_lock
from quant_core.infra.parquet import parquet_new
from quant_core.infra.publication import PublicationReader, write_object
from quant_core.premarket_state_checks import METHODS, ST, SUSPEND, TRADE, requests_for, validate_frame
from quant_core.provider import ProviderError
from quant_core.request_control import RequestController

DAY = "2026-12-16"
PREV = "2026-12-15"
NOW = datetime.fromisoformat(DAY + "T02:55:12.345678+08:00")
CODES = ["000001.SZ", "600000.SH", "300001.SZ"]


def replies():
    all_codes = CODES + ["832000.BJ"]

    def table(codes):
        return pd.DataFrame(dict(symbol=codes, date="20261216"))

    return {
        TRADE: table(CODES[:2]),
        ST: table(all_codes).assign(is_st=[True, False, False, False]),
        SUSPEND: table(all_codes).assign(is_suspended=[False, False, True, False]),
    }


class Fake:
    def __init__(self):
        self.frames = replies()
        self.sent = []
        self.sensitive_values = ()
        self.meta = {}
        self.last_metrics = {"http_calls": 1}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def transfer_metrics(self):
        return [
            dict(kind="business", request_id=method, request_body_bytes=1, response_body_bytes=10)
            for method in self.sent
        ]

    def fetch(self, method, params):
        self.sent.append(method)
        frame = self.frames[method]
        if isinstance(frame, Exception):
            raise frame
        return frame() if callable(frame) else frame


def baseline(settings, ok=True):
    root = settings.reports
    frame = pd.DataFrame(
        dict(
            stock_code=CODES,
            trade_date=pd.Timestamp(PREV),
            security_id=CODES,
            is_st=[False, True, False],
            is_suspended=[True, False, False],
            identity_warning=False,
        )
    )
    path = root / "identity.parquet"
    parquet_new(frame, path)
    market = write_object(
        settings, root, dict(months={"2026-10": dict(inputs=file_reference(settings, path))})
    )
    path = root / "daily.parquet"
    parquet_new(frame.drop(columns="security_id"), path)
    data = file_reference(settings, path)
    daily = dict(
        kind="closing_update_v1",
        as_of=PREV,
        dates=[PREV],
        baseline=market,
        published_at=PREV + "T21:00:00+08:00",
        days={PREV: dict(data=data, summary=dict(securities=3), source=write_object(settings, root, {}))},
    )
    daily_ref = write_object(settings, root, daily)
    audit = dict(
        kind="after_close_audit_v1",
        day=PREV,
        daily_release=daily_ref,
        finished=PREV + "T21:30:00+08:00",
        days={PREV: dict(daily=dict(ref=data, ok=ok, expected=3))},
    )
    json_new(root / "closing_update_v1/current.json", daily_ref)
    json_new(root / "after_close_audit_v1/current.json", write_object(settings, root, audit))


class StateTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(os.environ, {"QUANT_DATA_ROOT": temp.name}))
        self.s = load_settings()
        self.now = self.enterContext(patch.object(state, "_now", return_value=NOW))
        self.enterContext(patch("quant_core.lake.utc_now", return_value=NOW.isoformat()))
        self.sessions = self.enterContext(patch.object(state.clock, "sessions", return_value=(PREV, DAY, {})))
        self.fake = Fake()
        self.factory = self.enterContext(patch.object(capture, "provider_for", return_value=self.fake))
        self.enterContext(
            patch(
                "quant_core.provider.PandaDataProvider.__enter__",
                side_effect=AssertionError("network forbidden"),
            )
        )
        self.folder = state._folder(self.s, DAY)

    def collect(self):
        return state.run(self.s, write=True)

    def test_plan_readonly_fixed_scope_and_no_implicit_write(self):
        baseline(self.s)
        with self.assertRaisesRegex(ValueError, "write_flag"):
            state.run(self.s, write=1)
        self.assertTrue(state.run(self.s)["permitted"])
        self.assertEqual(state.plan(self.s)["requests"], requests_for(DAY))
        self.assertEqual([x["method"] for x in requests_for(DAY)], list(METHODS))
        self.assertEqual(state.status(self.s)["status"], "not_attempted")
        self.assertFalse(self.folder.exists())
        self.assertFalse(self.s.state.exists())
        self.factory.assert_not_called()

    def test_cli_rejects_unapproved_call(self):
        for args in (["run"], ["run", "--wri"]):
            p = subprocess.run(
                [sys.executable, "-B", str(PROJECT_ROOT / "scripts/premarket_state.py"), *args],
                check=False,
                capture_output=True,
            )
            self.assertEqual(p.returncode, 2)
            self.assertIn(b"--write", p.stderr)
        self.assertFalse(self.s.state.exists())

    def test_today_trading_day_and_beijing_time(self):
        baseline(self.s)
        for day in ("2026-12-15", "2026-12-17"):
            with self.assertRaises(ValueError):
                state.run(self.s, day=day, write=True)
        self.sessions.return_value = (PREV, "2026-12-17", {})
        with self.assertRaisesRegex(ValueError, "trading_session"):
            self.collect()
        self.sessions.return_value = (PREV, DAY, {})
        self.now.return_value = datetime.fromisoformat(DAY + "T01:15:00+00:00")
        with self.assertRaisesRegex(ValueError, "before_0915"):
            self.collect()
        self.factory.assert_not_called()
        self.assertFalse(self.folder.exists())

    def test_daily_not_accepted(self):
        baseline(self.s, False)
        with self.assertRaisesRegex(ValueError, "prior_daily_not_accepted"):
            self.collect()
        self.factory.assert_not_called()

    def test_guard_rechecks_the_planned_watch_version_inside_the_lock(self):
        baseline(self.s)
        before = state.plan(self.s)
        new = write_object(self.s, self.s.reports / "synthetic", {"revision": 2})
        with patch.object(state, "_refs", return_value=before["refs"] | dict(watch=new)):
            with self.assertRaisesRegex(ValueError, "preflight_changed"):
                state.run(self.s, day=DAY, write=True, expected_fingerprint=before["fingerprint"])
        self.factory.assert_not_called()
        self.assertFalse(self.folder.exists())

    def test_racing_claim_is_not_a_new_capture(self):
        baseline(self.s)
        before = state.plan(self.s)
        self.collect()
        with self.assertRaisesRegex(ValueError, "already_claimed"):
            state.run(self.s, day=DAY, write=True, expected_fingerprint=before["fingerprint"])
        self.assertEqual(self.fake.sent, list(METHODS))
        self.now.return_value = datetime.fromisoformat("2026-12-17T08:30:00+08:00")
        with self.assertRaisesRegex(ValueError, "outside_today"):
            state.run(self.s, day=DAY, write=True)
        self.assertEqual(state.status(self.s, day=DAY)["day"], DAY)

    def test_after_close_exclusion(self):
        baseline(self.s)
        for path in (
            self.s.state / "after_close.lock",
            self.s.reports / "closing_update_v1/update.lock",
        ):
            with exclusive_file_lock(path), self.assertRaises(LockHeldError):
                self.collect()
        self.factory.assert_not_called()

    def test_three_receipts_and_no_second_call(self):
        baseline(self.s)
        result = self.collect()
        self.assertEqual(result, state.status(self.s))
        self.assertEqual(result, self.collect())
        self.assertFalse(state.plan(self.s)["permitted"])
        self.assertEqual(self.fake.sent, list(METHODS))
        self.assertEqual(result["business_transfers"], 3)
        self.assertEqual(result["status"], "early_observation_only")
        self.assertEqual(result["counts"]["comparable"], 3)
        self.assertEqual(result["counts"]["changes"]["is_st"]["removed"], 1)
        self.assertEqual(result["counts"]["changes"]["is_suspended"]["added"], 1)
        self.assertEqual(result["calls"][0]["received_at"], NOW.isoformat())
        self.assertFalse(result["preopen_eligible"])
        self.assertFalse(result["executable"])
        self.assertIn("no_price_limits", result["limits"])
        self.assertIn("no_corporate_action_confirmation", result["limits"])
        self.assertFalse(self.s.catalog.exists())

    def test_partial_responses_and_missing_boolean(self):
        baseline(self.s)
        self.fake.frames[ST] = self.fake.frames[ST].iloc[1:]
        result = self.collect()
        self.assertEqual(result["status"], "incomplete_observation")
        self.assertEqual(result["counts"]["changes"]["is_st"]["missing"], 1)
        self.assertEqual(result["counts"]["changes"]["is_st"]["added"], 0)
        self.assertEqual(result["counts"]["comparable"], 2)

    def test_malformed_matrix(self):
        for problem in [
            replies()[ST].assign(is_st=["false", True, False, True]),
            replies()[ST].assign(date="20261215"),
            pd.concat([replies()[ST]] * 2),
            replies()[ST].iloc[:1],
        ]:
            self.assertIsNone(validate_frame(ST, problem, DAY)[0])

    def test_empty_result_saved(self):
        baseline(self.s)
        self.fake.frames[TRADE] = pd.DataFrame()
        result = self.collect()
        self.assertEqual(result["calls"][0]["state"], "empty")
        self.assertEqual(result["counts"]["comparable"], 0)
        self.assertEqual(result["counts"]["absent_from_both"], 0)
        self.assertEqual(len(list(self.s.raw.rglob("manifest.json"))), 3)
        self.assertEqual(result, self.collect())
        self.assertEqual(len(self.fake.sent), 3)

    def test_failed_authentication_http_is_reported_separately(self):
        baseline(self.s)

        class AuthFailure(Fake):
            def __enter__(self):
                raise ProviderError("authentication")

            def transfer_metrics(self):
                return [
                    dict(
                        kind="authentication",
                        request_id="login",
                        request_body_bytes=1,
                        response_body_bytes=5,
                    )
                ]

        self.factory.return_value = AuthFailure()
        result = self.collect()
        self.assertEqual(result["authentication_transfers"], 1)
        self.assertEqual(result["http_transfers"], 1)
        self.assertEqual(result["business_transfers"], 0)
        self.assertEqual(result["stop_reason"], "authentication")
        self.assertIsNone(result["fee_amount"])
        self.assertFalse(result["fees_verified"])
        self.assertEqual(result, self.collect())
        self.assertEqual(self.factory.call_count, 1)

    def test_capacity_changes_after_plan_do_not_spend_the_only_attempt(self):
        baseline(self.s)
        plan = state.plan(self.s)
        gate = capture._OneShotControl(self.s, DAY, self.now)
        with gate._connection() as db:
            db.execute(
                "insert into network_attempts values ('busy',?,?,'business',0,0,?,false,null)",
                [NOW.timestamp() - 120, DAY, gate.account_policy.daily_budget_bytes],
            )
            db.execute("insert into network_modules values('busy','stock_minute')")
        self.assertEqual(state.plan(self.s)["reason"], "premarket_account_hold")
        with self.assertRaisesRegex(ValueError, "premarket_account_hold"):
            state.run(self.s, write=True, expected_fingerprint=plan["fingerprint"])
        self.assertFalse(self.folder.exists())
        self.factory.assert_not_called()
        with gate._connection() as db:
            db.execute(
                "update network_attempts set finished=true, response_bytes=100 where attempt_id='busy'"
            )
        self.assertTrue(state.plan(self.s)["permitted"])
        self.assertTrue(self.collect()["before_cutoff"])

    def test_cannot_reuse_early_observation_for_monthly_trade_list(self):
        baseline(self.s)
        row = self.collect()
        self.assertFalse((self.s.state / (state.KIND + ".duckdb")).exists())
        self.assertFalse((self.s.raw / "pandadata").exists())
        self.assertEqual(len(list((self.s.raw / state.KIND).rglob("manifest.json"))), 3)
        self.assertTrue(row["before_cutoff"])
        self.assertEqual(row["confirmed_at"], NOW.isoformat())
        self.assertFalse(row["market_state_verified"])

    def test_crossing_cutoff_in_confirmation_marker_is_late(self):
        baseline(self.s)

        def cross(path, value):
            json_new(path, value)
            if path.name == "published.json":
                self.now.return_value = state.clock.cutoff(DAY)

        with patch.object(state, "json_new", side_effect=cross):
            out = self.collect()
        self.assertTrue(out["checked_before_cutoff"])
        self.assertEqual(out["published_at"], NOW.isoformat())
        self.assertEqual(out["confirmed_at"], state.clock.cutoff(DAY).isoformat())
        self.assertFalse(out["before_cutoff"])
        self.assertEqual(out["status"], "incomplete_observation")
        self.assertEqual(out, state.status(self.s))

    def test_marker_readback_witness_is_required_even_if_publication_exists(self):
        baseline(self.s)

        def interrupt(path, value):
            if path.name == "confirmation.json":
                raise OSError("interrupted")
            json_new(path, value)

        with patch.object(state, "json_new", side_effect=interrupt), self.assertRaises(OSError):
            self.collect()
        out = self.collect()
        self.assertFalse(out["before_cutoff"])
        self.assertEqual(out["published_at"], NOW.isoformat())
        self.assertIsNone(out["confirmed_at"])
        self.assertEqual(self.fake.sent, list(METHODS))
        json_new(
            self.folder / "confirmation.json", dict(manifest={}, publication={}, confirmed_at=NOW.isoformat())
        )
        with self.assertRaisesRegex(ValueError, "confirmation_mismatch"):
            state.status(self.s)

    def test_publication_after_cutoff_cannot_be_an_early_observation(self):
        baseline(self.s)

        def cross(path, value):
            json_new(path, value)
            if path.name == "release.json":
                self.now.return_value = state.clock.cutoff(DAY)

        with patch.object(state, "json_new", side_effect=cross):
            result = self.collect()
        self.assertTrue(result["checked_before_cutoff"])
        self.assertEqual(result["published_at"], state.clock.cutoff(DAY).isoformat())
        self.assertFalse(result["before_cutoff"])
        self.assertEqual(result["status"], "incomplete_observation")
        self.assertEqual(result, state.status(self.s))

    def test_interruption_before_publication_confirmation_and_old_receipt(self):
        baseline(self.s)

        def crash(path, value):
            if path.name == "published.json":
                raise OSError("interrupted")
            json_new(path, value)

        with patch.object(state, "json_new", side_effect=crash), self.assertRaises(OSError):
            self.collect()
        missing = state.status(self.s)
        self.assertFalse(missing["before_cutoff"] or missing["executable"])
        self.assertIsNone(missing["published_at"])
        self.assertEqual(self.collect()["status"], "incomplete_observation")
        self.assertEqual(len(self.fake.sent), 3)
        body = PublicationReader(self.s).json(missing["manifest"])["body"]
        body["before_cutoff"] = body.pop("checked_before_cutoff")
        body["status"] = "early_observation_only"
        legacy = write_object(
            self.s, self.folder / "releases", dict(body=body, version=state.fingerprint(body))
        )
        view = state._report(self.s, legacy, DAY)
        self.assertEqual(view["status"], "early_observation_only")
        self.assertTrue(view["checked_before_cutoff"])
        self.assertIsNone(view["before_cutoff"])
        self.assertIsNone(view["published_at"])

    def test_readback_difference_is_a_sanitized_validation_error(self):
        baseline(self.s)
        with (
            patch.object(pd.testing, "assert_frame_equal", side_effect=AssertionError("private detail")),
            self.assertRaisesRegex(ValueError, "premarket_data_readback_mismatch"),
        ):
            self.collect()
        result = self.collect()
        self.assertEqual(result["status"], "claimed_or_interrupted")
        self.assertIsNone(result["http_transfers"])
        self.assertEqual(len(self.fake.sent), 3)

    def test_network_error_not_retried_or_leaked(self):
        baseline(self.s)
        self.fake.frames[SUSPEND] = RuntimeError("do not print this")
        result = self.collect()
        self.assertEqual(result["stop_reason"], "RuntimeError")
        self.assertNotIn("do not print", json.dumps(result))
        self.assertEqual(result["calls"][2]["state"], "not_attempted")
        self.assertEqual(result, self.collect())
        self.assertEqual(len(self.fake.sent), 2)

    def test_crosses_cutoff(self):
        baseline(self.s)

        def late():
            self.now.return_value = state.clock.cutoff(DAY)
            return replies()[TRADE]

        self.fake.frames[TRADE] = late
        result = self.collect()
        self.assertFalse(result["before_cutoff"])
        self.assertEqual(result["calls"][0]["state"], "late_or_unordered")
        self.assertEqual(result["counts"]["comparable"], 0)
        self.assertEqual(self.fake.sent, [TRADE])

    def test_crash_claim_blocks_replay(self):
        baseline(self.s)
        with (
            patch.object(state, "_materialize", side_effect=RuntimeError("crash")),
            self.assertRaises(RuntimeError),
        ):
            self.collect()
        self.assertEqual(self.collect()["status"], "claimed_or_interrupted")
        self.assertEqual(len(self.fake.sent), 3)

    def test_readback_tamper(self):
        baseline(self.s)
        result = self.collect()
        reader = PublicationReader(self.s)
        doc = reader.json(result["manifest"])["body"]
        raw = doc["capture"]["calls"][0]["record"]
        (self.s.warehouse / raw["manifest_path"]).write_bytes(b"tamper")
        with self.assertRaises(ValueError):
            self.collect()
        self.assertEqual(len(self.fake.sent), 3)

    def test_duplicate_http_and_timeout_rejected(self):
        gate = capture._OneShotControl(self.s, DAY, self.now)
        with patch.object(RequestController, "acquire", return_value="slot") as base:
            gate.acquire(0, "authentication")
            gate.arm(TRADE)
            gate.acquire(0, "business")
            with self.assertRaises(ProviderError):
                gate.acquire(0, "business")
            with self.assertRaises(ProviderError):
                gate.arm(TRADE)
            gate.arm(SUSPEND)
            self.now.return_value = state.clock.cutoff(DAY)
            with self.assertRaises(ProviderError):
                gate.acquire(0, "business")
            self.assertEqual(base.call_count, 2)

    def test_ledger_reservation_and_response_count(self):
        gate = capture._OneShotControl(self.s, DAY, self.now)
        with patch("quant_core.request_control.load_request_policy", side_effect=AssertionError):
            gate.clock = lambda: NOW.timestamp()
            gate.arm(TRADE)
            identifier = gate.acquire(10, "business")
            gate.finish(identifier, 20)
            with gate._connection() as db:
                rows = db.execute(
                    "SELECT kind,request_bytes,response_bytes,finished FROM network_attempts"
                ).fetchall()
        self.assertEqual(rows, [("business", 10, 20, True)])

    def test_suspension_conflict_and_unseen_code(self):
        baseline(self.s)
        self.fake.frames[SUSPEND].loc[0, "is_suspended"] = True
        self.fake.frames[TRADE].loc[2] = ["000002.SZ", "20261216"]
        result = self.collect()
        self.assertEqual(result["counts"]["overlaps"], 1)
        self.assertEqual(result["counts"]["roster_extras"], 1)
        self.assertEqual(result["counts"]["comparable"], 2)
        self.assertFalse(result["market_state_verified"])

    def test_wait_crossing_cutoff_closes_reservation(self):
        gate = capture._OneShotControl(self.s, DAY, self.now)

        def cross(*args):
            self.now.return_value = state.clock.cutoff(DAY)
            return "slot"

        with (
            patch.object(RequestController, "acquire", side_effect=cross),
            patch.object(RequestController, "finish") as close,
        ):
            with self.assertRaises(ProviderError):
                gate.acquire(0, "authentication")
            close.assert_called_once_with("slot", 0, "premarket_deadline")

    def test_risk_scope_and_boolean_errors_are_not_valid(self):
        baseline(self.s)
        self.fake.frames[ST]["is_st"] = [False, None, True, False]
        result = self.collect()
        self.assertEqual(result["calls"][2]["state"], "invalid_boolean")
        self.assertEqual(result["counts"]["changes"]["is_st"]["missing"], 3)
        self.assertEqual(result["counts"]["comparable"], 0)
        self.assertIn("risk_warning_scope_unverified", result["limits"])
