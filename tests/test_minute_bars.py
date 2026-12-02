from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import duckdb
import pandas as pd

from quant_core.lake import json_new, parquet_new
from quant_core.market_month import file_reference
from quant_core.minute_catalog import bars, connect, index_day
from quant_core.minute_completion import finalize
from quant_core.minute_evidence import verify_published
from quant_core.minute_job import Backfill, finish_history, resume_recorded_wait
from quant_core.minute_quality import QUALITY_SHA, publish_day
from quant_core.minute_source import (
    DAILY_POST,
    METHODS,
    PRICE,
    batches,
    decode_received_parquet,
    parameters,
)
from quant_core.provider import ProviderError
from quant_core.request_control import BILLING_TIMEZONE, MODULE_METER_VERSION, MarketModulePolicy, RequestController, RequestPolicy


class MinuteTests(unittest.TestCase):
    def test_restart_resumes_existing_quota_deadline_before_login(self):
        import json

        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            now = datetime(2025, 3, 3, 23, 59, 59, tzinfo=BILLING_TIMEZONE)
            wake = datetime(2025, 3, 4, 0, 0, 1, tzinfo=BILLING_TIMEZONE)
            tick = [now.timestamp()]

            def advance(seconds):
                tick[0] += seconds

            previous = dict(
                phase="waiting_quota",
                day="2025-03-03",
                category="client_daily_limit",
                resume_at=wake.isoformat(),
                pid=-1,
            )
            with (
                patch("quant_core.minute_job.time.time", side_effect=lambda: tick[0]),
                patch("quant_core.minute_job.time.sleep", side_effect=advance),
                patch("quant_core.minute_job.MinuteProvider") as provider,
            ):
                resume_recorded_wait(folder, previous)
                self.assertEqual(tick[0], now.timestamp())
                previous.update(quota_meter=MODULE_METER_VERSION, quota_module="stock_minute")
                resume_recorded_wait(folder, previous)
                provider.assert_not_called()
            self.assertEqual(tick[0], wake.timestamp())
            output = json.loads((folder / "run.json").read_bytes())
            self.assertEqual(output["resumed_from_pid"], -1)
            self.assertEqual(output["category"], "client_daily_limit")

    def test_global_views_follow_same_month_and_cross_year_publications(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            s = SimpleNamespace(warehouse=root, data_root=root, state=root)
            days = ["2024-12-30", "2024-12-31", "2025-01-02"]
            for day in days:
                file = root / (day + ".parquet")
                parquet_new(pd.DataFrame({"trade_date": [day]}), file)
                pointer = file_reference(s, file)
                doc = dict(
                    trade_date=day,
                    version=day,
                    files={key: pointer for key in ("plain", "post", "coverage")},
                    statistics={},
                )
                manifest = root / (day + ".json")
                json_new(manifest, doc)
                index_day(s, file_reference(s, manifest), doc)
            with connect(s, read_only=True) as db:
                for name in ("minute_plain", "minute_post", "minute_coverage"):
                    self.assertEqual(
                        [
                            r[0]
                            for r in db.execute(
                                f"select trade_date from {name} order by trade_date"
                            ).fetchall()
                        ],
                        days,
                    )

    def test_received_wire_fallback_checks_entire_file_and_scope(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            params = parameters(METHODS["post"], ["000001.SZ"], "2025-03-03")
            row = dict(
                symbol="000001.SZ",
                date="20250303",
                minute="093100",
                datetime="2025-03-03 09:31:00",
                volume=2.4,
                amount=240.0,
                num_trades=1,
                **{name: 10.0 for name in PRICE},
            )
            file = root / "response.parquet"
            parquet_new(pd.DataFrame([row]), file)
            wire = file.read_bytes()
            s = SimpleNamespace(raw=root)
            info = dict(
                content_length=str(len(wire)),
                http_status=200,
                content_type="application/x-parquet",
                encoding="",
            )
            self.assertEqual(decode_received_parquet(s, wire, info, params).volume.iloc[0], 2.4)
            for body, meta, request in (
                (wire, dict(info, http_status=403), params),
                (wire, dict(info, content_type="application/json"), params),
                (wire, dict(info, encoding="gzip"), params),
                (wire, dict(info, content_length=1), params),
                (wire[:-4], dict(info, content_length=None), params),
                (b"PAR1junkPAR1", dict(info, content_length=None), params),
                (wire, info, dict(params, symbol=["600000.SH"])),
                (wire, info, dict(params, end_date="20250302")),
            ):
                with self.subTest(meta=meta, request=request["symbol"]), self.assertRaises(ProviderError):
                    decode_received_parquet(s, body, meta, request)

    def test_final_automatic_repair_is_planned_once_for_transfer_gaps(self):
        import json

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            s = SimpleNamespace(warehouse=root, data_root=root)
            folder = root / "job"
            (folder / "days").mkdir(parents=True)
            plan_ref = dict(path="plan", sha256="a" * 64)
            days = ["2025-03-03", "2025-03-04", "2025-03-05"]
            for day, cause in zip(days, ("request_failed", "daily_price_difference", "accepted")):
                manifest = root / (day + ".json")
                json_new(manifest, {"statistics": {"post": {"coverage": {cause: 1}}}})
                json_new(
                    folder / "days" / (day + ".json"),
                    dict(
                        publication=file_reference(s, manifest),
                        daily_comparison_failed=["000001.SZ"] if day == days[-1] else [],
                    ),
                )
            plan = dict(days=days)
            with patch(
                "quant_core.minute_completion.finalize",
                return_value=dict(phase="finished_with_gaps", report={"path": "end.html"}),
            ) as final:
                result = finish_history(s, folder, plan_ref, plan, automatic=True)
                self.assertEqual(result["phase"], "repair_pending")
                scope = json.loads((root / result["repair_plan"]["path"]).read_bytes())
                self.assertEqual(scope, dict(plan=plan_ref, days=[days[0], days[-1]]))
                final.assert_not_called()
                with self.assertRaisesRegex(ValueError, "minute_automatic_repair_incomplete"):
                    finish_history(s, folder, plan_ref, plan, automatic=True)
                for day in scope["days"]:
                    cp = folder / "days" / (day + ".json")
                    cp.write_text(
                        json.dumps(dict(json.loads(cp.read_bytes()), automatic_repair=result["repair_plan"])),
                        encoding="utf8",
                    )
                self.assertEqual(
                    finish_history(s, folder, plan_ref, plan, automatic=True)["phase"], "finished_with_gaps"
                )

    def test_worker_wakes_at_module_billing_reset(self):
        with TemporaryDirectory() as tmp, patch("quant_core.minute_job.RequestController"):
            root = Path(tmp)
            worker = Backfill(SimpleNamespace(reports=root), root, True)
            for start, expected in (
                ("2025-03-03T21:59:59", "2025-03-04T00:00:01"),
                ("2025-03-03T23:59:59", "2025-03-04T00:00:01"),
            ):
                tick = [datetime.fromisoformat(start).replace(tzinfo=BILLING_TIMEZONE).timestamp()]

                def advance(seconds):
                    tick[0] += seconds

                worker.control = RequestController(
                    SimpleNamespace(state=root), policy=RequestPolicy(), clock=lambda: tick[0], sleep=advance,
                    market_policy=MarketModulePolicy(daily_budget_bytes=155, response_cap_bytes=100),
                )
                if not worker.control.path.is_file():
                    rid = worker.control.acquire(2, "business", "stock_minute")
                    worker.control.finish(rid, 55)
                self.assertFalse(worker.control.market_request_fits_today("stock_minute"))
                provider = Mock()
                provider.__exit__ = Mock()
                worker.provider = provider
                with (
                    patch("quant_core.minute_job.time.time", side_effect=lambda: tick[0]),
                    patch("quant_core.minute_job.time.sleep", side_effect=advance),
                ):
                    worker.pause("client_daily_limit", "stock_minute")
                self.assertEqual(
                    datetime.fromtimestamp(tick[0], BILLING_TIMEZONE).strftime("%Y-%m-%dT%H:%M:%S"), expected
                )
                provider.__exit__.assert_called_once()
                self.assertIsNone(worker.provider)

    def test_repeated_supplier_rate_limits_keep_short_backoff_with_available_volume(self):
        import json
        with TemporaryDirectory() as tmp, patch("quant_core.minute_job.RequestController"):
            folder = Path(tmp)
            worker = Backfill(SimpleNamespace(reports=folder), folder, True)
            tick = datetime(2026, 11, 29, 10, tzinfo=BILLING_TIMEZONE).timestamp()
            worker.control.clock.return_value = tick
            worker.control.next_retry_at.return_value = tick + 60
            worker.control.policy_for.return_value = RequestPolicy()
            with patch("quant_core.minute_job.wait_until") as waited:
                for _ in range(3):
                    worker.pause("rate_limit", "stock_minute")
            self.assertEqual(waited.call_args.args, (tick+241,))
            self.assertEqual(json.loads((folder/"run.json").read_bytes())["category"], "rate_limit")

    def test_scope_and_deterministic_batches(self):
        stocks = ["000001.SZ", "000002.SZ", "600000.SH"]
        frame = pd.DataFrame({"stock_code": stocks, "is_suspended": [True, False, False]})
        self.assertEqual(sorted(sum(batches(frame, 2), [])), stocks)
        self.assertEqual(batches(frame, 2), batches(frame.iloc[::-1], 2))
        self.assertEqual(parameters(METHODS["post"], stocks, "2025-03-03")["frequency"], "1m")
        for name, codes, end in [
            ("get_stock_min_pre", stocks, None),
            (METHODS["plain"], stocks, "2025-03-04"),
            (METHODS["plain"], ["831000.BJ"], None),
        ]:
            with self.subTest(name=name, end=end), self.assertRaises(ValueError):
                parameters(name, codes, "2025-03-03", end)

    def test_price_gates_native_units_catalog_and_replay(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            s = SimpleNamespace(
                warehouse=root,
                data_root=root,
                raw=root / "raw",
                core=root / "core",
                state=root / "state",
                reports=root / "reports",
            )
            s.state.mkdir()
            day = "2025-03-03"
            codes = [f"00000{i}.SZ" for i in range(1, 8)]
            universe = pd.DataFrame(
                dict(
                    stock_code=codes,
                    security_id=["ID-" + c for c in codes],
                    identity_warning=False,
                    is_suspended=[False, True, False, False, False, False, False],
                    units_verified=True,
                    volume_shares=2400.0,
                    amount_cny=12000.0,
                    open_post=20.0,
                    close_post=20.0,
                    **{k: 10.0 for k in PRICE},
                )
            )
            times = pd.date_range(day + " 09:31", periods=120, freq="min").append(
                pd.date_range(day + " 13:01", periods=120, freq="min")
            )

            def receipt(method, frame):
                target = s.raw / method
                target.mkdir(parents=True)
                file = target / "data.parquet"
                parquet_new(frame, file)
                meta = target / "receipt.json"
                json_new(
                    meta,
                    dict(
                        method=method,
                        params=parameters(method, codes, day),
                        data=file_reference(s, file),
                        wire=file_reference(s, file),
                        rows=len(frame),
                    ),
                )
                return file_reference(s, meta)

            groups = {}
            for adj, method in METHODS.items():
                parts = []
                for i, code in enumerate(codes):
                    if i == 3:
                        continue
                    raw_vol = 10.0 if adj == "plain" else 2.5
                    frame = pd.DataFrame(
                        dict(
                            symbol=code,
                            date="20250303",
                            minute=times.strftime("%H%M%S"),
                            datetime=times.strftime("%Y-%m-%d %H:%M:%S"),
                            volume=0.0 if i in (1, 6) else raw_vol,
                            amount=0.0 if i in (1, 6) else 50.0,
                            num_trades=0.0 if i in (1, 6) else 1.0,
                            **{k: 10.0 if adj == "plain" else 20.0 for k in PRICE},
                        )
                    )
                    if i == 2 and adj == "post":
                        frame.loc[0, "high"] = 21.0
                    if i == 4:
                        frame = pd.concat([frame, frame.iloc[:1]])
                    if i == 5 and adj == "plain":
                        frame.loc[0, "amount"] = 70.0
                        frame.loc[[0, 1], "volume"] = [9.5, 10.5]
                    parts.append(frame)
                groups[adj] = [receipt(method, pd.concat(parts, ignore_index=True))]
            daily = receipt(
                DAILY_POST, pd.DataFrame(dict(symbol=codes, date="20250303", **{k: 20.0 for k in PRICE}))
            )
            args = (s, day, {"frozen": "synthetic"}, universe, groups, [daily], {k: [] for k in METHODS})
            ref, publication = publish_day(*args)
            self.assertEqual(publish_day(*args)[0], ref)
            for _ in range(2):
                index_day(s, ref, publication)
            with connect(s, read_only=True) as db:
                self.assertEqual(db.execute("select count(*) from minute_partitions").fetchone()[0], 1)
                self.assertEqual(db.execute("select count(*) from minute_plain").fetchone()[0], 720)
                self.assertEqual(db.execute("select count(*) from minute_post").fetchone()[0], 480)
                self.assertEqual(db.execute("select count(volume_shares) from minute_post").fetchone()[0], 0)
                self.assertEqual(
                    db.execute(
                        "select count(volume_shares),count(amount_cny) from minute_plain where stock_code=?",
                        [codes[5]],
                    ).fetchone(),
                    (0, 0),
                )
                statuses = dict(
                    db.execute(
                        "select stock_code,status from minute_coverage where adjustment='post'"
                    ).fetchall()
                )
                self.assertEqual(
                    [statuses[x] for x in codes],
                    [
                        "accepted",
                        "suspended_zero_bars",
                        "daily_price_difference",
                        "vendor_no_rows",
                        "duplicate_or_invalid_timestamp",
                        "accepted",
                        "zero_activity_unconfirmed",
                    ],
                )
            rows = bars(s, day, day, "post", symbol=codes[0], limit=2)
            audit = verify_published(s, day, day)
            self.assertEqual(audit["counts"]["plain"], {"rows": 720, "security_days": 3})
            self.assertEqual([r["bar_time"].minute for r in rows], [31, 32])
            self.assertEqual(rows[0]["volume_native"], 2.5)
            folder = root / "test-job"
            (folder / "days").mkdir(parents=True)
            plan = {
                "from": day,
                "through": day,
                "days": {day: "source"},
                "sources": {"source": {"frozen": "synthetic"}},
            }
            plan_ref = {"path": "synthetic", "sha256": "a" * 64}
            json_new(
                folder / "days" / (day + ".json"),
                {"plan": plan_ref, "publication": ref, "quality_sha256": QUALITY_SHA},
            )
            notifier = Mock(return_value="synthetic_notice")
            with self.assertRaises(ValueError):
                finalize(
                    s,
                    folder,
                    plan_ref,
                    dict(plan, days={day: "source", "2025-03-04": "source"}),
                    notifier=notifier,
                )
            notifier.assert_not_called()
            result = finalize(s, folder, plan_ref, plan, notifier=notifier)
            self.assertEqual(result["phase"], "finished_with_gaps")
            self.assertIn("仍有待核", (s.warehouse / result["report"]["path"]).read_text(encoding="utf8"))
            self.assertEqual(finalize(s, folder, plan_ref, plan, notifier=notifier), result)
            notifier.assert_called_once()

    def test_quota_reuses_request_without_spending_failure_retries(self):
        with (
            TemporaryDirectory() as tmp,
            patch("quant_core.minute_job.RequestController"),
            patch("quant_core.minute_job.cached_raw", return_value=None),
        ):
            root = Path(tmp)
            (root / "attempts").mkdir()
            worker = Backfill(SimpleNamespace(reports=root), root, True)
            worker.provider = object()
            with (
                patch.object(worker, "pause") as pause,
                patch(
                    "quant_core.minute_job.save_response",
                    side_effect=[ProviderError("client_daily_limit"), {"path": "cached"}],
                ),
            ):
                refs, missing = worker.request("get_stock_min", {"symbol": ["000001.SZ"]})
            self.assertEqual(refs, [{"path": "cached"}])
            self.assertFalse(missing)
            pause.assert_called_once_with("client_daily_limit", "stock_minute")
            self.assertFalse(list((root / "attempts").iterdir()))

    def test_failed_group_splits_and_checkpointed_children_are_reused(self):
        with TemporaryDirectory() as tmp, patch("quant_core.minute_job.RequestController"):
            root = Path(tmp)
            (root / "attempts").mkdir()
            worker = Backfill(SimpleNamespace(reports=root), root, False)
            worker.provider = object()
            cached = {}
            calls = []

            def get_cached(settings, method, params):
                return cached.get(tuple(params["symbol"]))

            def save(settings, provider, method, params):
                group = tuple(params["symbol"])
                calls.append(len(group))
                if len(group) > 32:
                    raise ProviderError("interface_exception")
                cached[group] = {"path": group[0]}
                return cached[group]

            params = {"symbol": [f"{i:06d}.SZ" for i in range(1, 41)]}
            with (
                patch("quant_core.minute_job.cached_raw", side_effect=get_cached),
                patch("quant_core.minute_job.save_response", side_effect=save),
                patch("quant_core.minute_job.time.sleep"),
            ):
                first = worker.request("get_stock_min", params)
                self.assertEqual(worker.request("get_stock_min", params), first)
            self.assertEqual(calls, [40, 40, 40, 20, 20])
            self.assertEqual(len(first[0]), 2)
            self.assertFalse(first[1])

    def test_sibling_groups_continue_and_later_recovery_is_bounded(self):
        with TemporaryDirectory() as tmp, patch("quant_core.minute_job.RequestController"):
            root = Path(tmp)
            (root / "attempts").mkdir()
            worker = Backfill(SimpleNamespace(reports=root), root, False)
            worker.provider = SimpleNamespace(last_metrics=dict(response_body_bytes=200, responses=[]))
            codes = [f"{i:06d}.SZ" for i in range(1, 129)]
            calls = []

            def save(settings, provider, method, params):
                calls.append(tuple(params["symbol"]))
                if params["symbol"][0] < codes[64]:
                    raise ProviderError("interface_exception")
                return {"path": "valid"}

            with (
                patch("quant_core.minute_job.cached_raw", return_value=None),
                patch("quant_core.minute_job.save_response", side_effect=save),
                patch("quant_core.minute_job.time.sleep"),
            ):
                refs, missing = worker.request(METHODS["post"], {"symbol": codes})
                self.assertTrue(refs)
                self.assertEqual(missing, set(codes[:64]))
                self.assertGreater(len(calls), 6)
                leaf = {"symbol": codes[:32]}
                previous = len(calls)
                worker.request(METHODS["post"], leaf)
                self.assertEqual(len(calls), previous)
                with patch("quant_core.minute_job.time.time", return_value=10**10):
                    worker.request(METHODS["post"], leaf)
                self.assertEqual(len(calls), previous + 1)

    def test_supporting_daily_comparison_can_yield_to_closing_job(self):
        with TemporaryDirectory() as tmp, patch("quant_core.minute_job.RequestController"):
            root = Path(tmp)
            (root / "closing_update_v1").mkdir()
            (root / "closing_update_v1" / "update.lock").write_bytes(b"0")
            worker = Backfill(SimpleNamespace(reports=root), root, False)
            with (
                patch("quant_core.minute_job.exclusive_file_lock", side_effect=RuntimeError()),
                self.assertRaises(ProviderError) as caught,
            ):
                worker.yield_to_closing()
            self.assertEqual(caught.exception.category, "closing_job_active")
