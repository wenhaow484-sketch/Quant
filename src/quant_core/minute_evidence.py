"""Read-only comparisons and resource measurements against pinned inputs."""

from collections import Counter
from contextlib import contextmanager
from datetime import datetime
import errno
import shutil
import json
import sys
import time

import duckdb

from .minute_catalog import partitions
from .minute_source import DAILY_POST, KIND, METHODS, batches, day_reference, parameters
from .published_experiments import PublicationReader
from .request_control import BILLING_TIMEZONE, MARKET_MODULES, METERED_REQUESTS, RequestController, quota_module


def compare_closes(settings, left, right):
    """Compare consecutive published sessions by stable ID, including price exceptions in a separate stratum."""
    reader = PublicationReader(settings)
    refs = [reader.json(x)["files"]["coverage"] for x in (left, right)]
    paths = [str(reader.file(x)) for x in refs]
    with duckdb.connect() as db:
        cursor = db.execute(
            """with paired as (
          select r.status='accepted' and l.status='accepted' both_accepted,
            r.m_close/l.m_close-1 minute_return,r.frozen_close_post/l.frozen_close_post-1 daily_return,
            r.close_to_frozen_post/l.close_to_frozen_post-1 scale_drift
          from read_parquet(?) l join read_parquet(?) r using(security_id)
          where l.adjustment='post' and r.adjustment='post' and l.trade_date<r.trade_date
          and not l.identity_warning and not r.identity_warning and not l.is_suspended and not r.is_suspended
          and l.n=240 and r.n=240 and l.value_ok and r.value_ok and l.session_ok and r.session_ok
          and l.n_times=240 and r.n_times=240 and l.batch_ok and r.batch_ok
          and least(l.m_close,r.m_close,l.frozen_close_post,r.frozen_close_post)>0
          and isfinite(l.frozen_close_post) and isfinite(r.frozen_close_post)
        ) select both_accepted,count(*) securities,median(abs(minute_return-daily_return)) median_return_error,
           max(abs(minute_return-daily_return)) max_return_error,max(abs(scale_drift)) max_relative_scale_drift,
           countif(abs(minute_return-daily_return)>0.0001) over_one_basis_point
          from paired group by both_accepted order by both_accepted desc""",
            paths,
        )
        rows = [dict(zip((c[0] for c in cursor.description), r)) for r in cursor.fetchall()]
    return dict(left=left, right=right, comparison=rows)


def measurements(settings, plan, sample_days=5):
    reader = PublicationReader(settings)
    dates = {}
    frozen: Counter[str] = Counter()
    closing_identity = {}
    with duckdb.connect() as db:
        for source in plan["sources"].values():
            grouped = db.execute(
                """select cast(cast(trade_date as date) as varchar),count(*),count(distinct stock_code),
                countif(is_suspended),countif(is_suspended is null),countif(identity_warning or identity_warning is null)
                from read_parquet(?) group by trade_date""",
                [str(reader.file(source["daily"]))],
            ).fetchall()
            if source["kind"] == "history":
                origin = reader.json(source["source"]["price_plan"])
                if (
                    sorted(d.replace("-", "") for d in source["calendar"]) != sorted(origin["calendar"])
                    or sum(row[1] for row in grouped) != origin["expected_security_days"]
                ):
                    raise ValueError("minute_frozen_source_market_plan_mismatch")
                frozen["verified_historical_months"] += 1
            for day, n, distinct, suspended, unknown, identity_warning in grouped:
                if day in plan["days"]:
                    dates[day] = int(n)
                    frozen.update(
                        duplicate_codes=n - distinct,
                        suspended=suspended,
                        unknown_suspension=unknown,
                        identity_warning=identity_warning,
                    )
        closing = [source for source in plan["sources"].values() if source["kind"] == "closing"]
        historical = [source for source in plan["sources"].values() if source["kind"] == "history"]
        if closing and historical:
            anchor = closing[0]["identity"]
            if any(src["identity"] != anchor for src in closing):
                raise ValueError("minute_closing_identity_anchor_conflict")
            closing_files = sorted({str(reader.file(src["daily"])) for src in closing})
            fresh = [
                r[0]
                for r in db.execute(
                    """select distinct c.stock_code from read_parquet(?,hive_partitioning=false) c
                anti join (select stock_code from read_parquet(?,hive_partitioning=false)
                qualify trade_date=max(trade_date) over()) a using(stock_code) order by c.stock_code""",
                    [closing_files, str(reader.file(anchor))],
                ).fetchall()
            ]
            history_files = sorted({str(reader.file(src["daily"])) for src in historical})
            prior = (
                db.execute(
                    """select distinct stock_code,security_id from read_parquet(?,hive_partitioning=false)
                where stock_code=any(?) order by stock_code,security_id""",
                    [history_files, fresh],
                ).fetchall()
                if fresh
                else []
            )
            closing_identity = dict(
                anchor=anchor, new_codes=fresh, previous_identities_in_planned_history=prior
            )
    if set(dates) != set(plan["days"]):
        raise ValueError("minute_inventory_calendar_mismatch")
    published = partitions(settings, plan["from"], plan["through"])
    totals: Counter[str] = Counter()
    for p in published[:sample_days]:
        record = reader.json(p["ref"])
        totals["security_days"] += dates[p["day"]]
        for refs in record["inputs"]["raw"].values():
            for ref in refs:
                receipt = reader.json(ref)
                totals["minute_response_bytes"] += receipt["wire_bytes"]
                totals["sdk_seconds"] += receipt["metrics"]["sdk_elapsed_seconds"]
                totals["business_requests"] += 1
        totals["core_bytes"] += sum(reader.file(x).stat().st_size for x in record["files"].values())
    policy = RequestController(settings).market_policy
    result = dict(
        expected_security_days=sum(dates.values()),
        sessions=len(dates),
        months=len({x[:7] for x in dates}),
        sample_days=[p["day"] for p in published[:sample_days]],
        sample=dict(totals),
        free_bytes=shutil.disk_usage(settings.warehouse).free,
        per_day_pool=dates,
        frozen_checks=dict(frozen),
        closing_identity=closing_identity,
    )
    if totals["security_days"]:
        scale = sum(dates.values()) / totals["security_days"]
        estimated = policy.estimated_bytes(
            round(scale * totals["minute_response_bytes"]), round(scale * totals["business_requests"])
        )
        available = (
            policy.daily_budget_bytes
            - policy.external_reserve_bytes
            - policy.estimated_bytes(policy.response_cap_bytes + 1)
        )
        result.update(
            projected_minute_wire_bytes=round(scale * totals["minute_response_bytes"]),
            projected_core_bytes=round(scale * totals["core_bytes"]),
            projected_sdk_hours=round(scale * totals["sdk_seconds"] / 3600, 1),
            projected_billing_days_at_sample_density=round(estimated / available, 1),
        )
    return result


@contextmanager
def read_ledger_lock(path):
    """Use the ledger writer's existing lock byte with a read-only file handle."""
    with path.open("rb") as handle:
        if sys.platform == "win32":
            import msvcrt

            def acquire():
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBRLCK, 1)

            def release():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)

            def release():
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

        until = time.monotonic() + 10
        while True:
            try:
                acquire()
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or time.monotonic() >= until:
                    raise
                time.sleep(0.05)
        try:
            yield
        finally:
            release()


def billing_today(settings, day=None):
    day = day or datetime.now(BILLING_TIMEZONE).date().isoformat()
    control = RequestController(settings)
    path = settings.state / "api_control.duckdb"
    if not path.is_file():
        return {"day": day, "modules": {}, "transfers": 0}
    with (
        read_ledger_lock(settings.state / "api_control.lock"),
        duckdb.connect(str(path), read_only=True) as db,
    ):
        classified = db.execute("select count(*) from information_schema.tables where table_name='network_modules'").fetchone()[0]
        source = METERED_REQUESTS if classified else """select *,case when kind='authentication'
            then 'other' else 'unclassified' end as module from network_attempts"""
        rows = db.execute(f"""select module,count(*),sum(request_bytes),sum(response_bytes),
            sum(case when finished then 0 else reserved_bytes end),
            sum(case when finished then response_bytes else reserved_bytes end),
            countif(not finished),count(*) filter(where finished and category='network_or_timeout')
            from ({source}) where day=? group by module""", [day]).fetchall()
        has_state = db.execute("select count(*) from information_schema.tables where table_name='network_state'").fetchone()[0]
        blocked_until = control._state(db,'account_day_blocked_until') if has_state else 0.
    groups = {row[0]: row[1:] for row in rows}
    account_used = sum(row[5] for row in rows)
    account_cap = control.account_policy.daily_budget_bytes
    today = datetime.now(BILLING_TIMEZONE)
    server_blocked = day == today.date().isoformat() and today.timestamp() < blocked_until
    remaining = 0 if server_blocked else max(0,account_cap-account_used)
    empty = (0, 0, 0, 0, 0, 0, 0)
    unknown = groups.get('unclassified', empty)
    modules = {}
    for module in (*MARKET_MODULES, 'other'):
        n, sent, received, held, billed, unfinished, settled_timeouts = groups.get(module, empty)
        policy = control.policy_for(module)
        estimate = control.charge(module, n + unknown[0], sent + unknown[1], billed + unknown[4])
        modules[module] = dict(transfers=n, request_bytes=sent, response_bytes=received,
            unfinished_reserved_bytes=held, unfinished_transfers=unfinished, settled_timeouts=settled_timeouts,
            estimated_bytes_including_unknown=estimate,
            response_gib=round(received / 1024**3, 4), budget_bytes=policy.daily_budget_bytes,
            remaining_bytes=min(remaining,max(0, policy.daily_budget_bytes-estimate)), requests_per_minute=policy.requests_per_minute,
            next_response_reservation_bytes=policy.response_cap_bytes+1)
    return dict(day=day, modules=modules, unclassified_transfers=unknown[0],
                account=dict(budget_bytes=account_cap,used_or_reserved_bytes=account_used,remaining_bytes=remaining,
                             server_blocked=server_blocked,requests_per_minute=control.account_policy.requests_per_minute),
                transfers=sum(r[1] for r in rows))


def reconcile_legacy_billing(settings, day, reported_g, reported_calls):
    """Attach existing business transfers to their product using byte-matched receipts. Safe to repeat."""
    from datetime import date
    from .market_factor_store import write_object
    if date.fromisoformat(day).isoformat() != day or not 0 <= reported_g <= 5 or reported_calls < 0:
        raise ValueError("invalid_dashboard_observation")
    control = RequestController(settings)
    with control._connection() as db:
        expected = {i: (s,r) for i,s,r in db.execute("""select attempt_id,request_bytes,response_bytes
            from network_attempts where day=? and kind='business'""", [day]).fetchall()}
    tags = {}

    def add(identifier, method, sent, received):
        if identifier not in expected:
            return
        module = quota_module(method)
        if (module not in MARKET_MODULES or expected[identifier] != (sent, received)
                or tags.setdefault(identifier, module) != module):
            raise ValueError("module_evidence_mismatch")

    for method in (*METHODS.values(), DAILY_POST):
        for path in (settings.raw / KIND / method).glob("*/*/receipt.json"):
            item = json.loads(path.read_bytes())
            if item["method"] != method:
                raise ValueError("module_receipt_path_mismatch")
            for attempt in item["metrics"]["responses"]:
                if attempt["kind"] == "business":
                    add(attempt["request_id"], method, attempt["request_body_bytes"], attempt["response_body_bytes"])
    for path in (settings.reports / KIND / "jobs").glob("*/decode_incidents/*.json"):
        event = json.loads(path.read_bytes())
        for case in event["cases"]:
            for failure in case["prior_failures"]:
                add(failure["ledger_attempt_id"], event["method"], failure["request_bytes"], failure["response_bytes"])

    with control._connection() as db:
        db.execute("begin")
        try:
            existing = dict(db.execute("""select attempt_id,module from network_modules
                join network_attempts using(attempt_id) where day=?""", [day]).fetchall())
            if any(i in existing and existing[i] != m for i,m in tags.items()):
                raise ValueError("existing_module_conflict")
            new = [(i,m) for i,m in tags.items() if i not in existing]
            if new:
                db.executemany("insert into network_modules values (?,?)", new)
            db.execute("commit")
        except BaseException:
            db.execute("rollback")
            raise
    totals = billing_today(settings, day)
    minute = totals["modules"]["stock_minute"]
    result = dict(billing_day=day, source="user_reported_pandadata_module_dashboard",
                  dashboard=dict(module="stock_minute", calls=reported_calls, displayed_g=reported_g),
                  ledger=totals, matched_historical_ids=len(tags), newly_attributed=len(new),
                  calls_match=reported_calls == minute["transfers"],
                  displayed_g_matches_response_gib=reported_g == round(minute["response_bytes"] / 1024**3, 2))
    result["reference"] = write_object(settings, settings.reports / KIND / "quota_reconciliation", result)
    return result


def inventory(settings, plan, selected):
    """Exact inventory on demand. Count archived bodies separately from deduplicated accepted identities."""
    from collections import defaultdict

    reader = PublicationReader(settings)
    days = set(plan["days"])
    indexed = {p["day"] for p in selected}
    incomplete: defaultdict[str, dict[str, Counter[str]]] = defaultdict(dict)
    all_seen = set()
    totals = {}
    for method in (*METHODS.values(), DAILY_POST):
        amounts: Counter[str] = Counter()
        root = settings.raw / KIND / method
        months = sorted({d[:7].replace("-", "") for d in days})
        for month in months:
            for manifest in (root / month).glob("*/receipt.json"):
                receipt = json.loads(manifest.read_bytes())
                q = receipt["params"]
                if q["start_date"] < plan["from"].replace("-", "") or q["end_date"] > plan["through"].replace(
                    "-", ""
                ):
                    continue
                amounts.update(
                    requests=1,
                    rows=receipt["rows"],
                    response_body_bytes=receipt["wire_bytes"],
                    request_body_bytes=receipt["metrics"]["request_body_bytes"],
                )
                if method == DAILY_POST:
                    continue
                day = f"{q['start_date'][:4]}-{q['start_date'][4:6]}-{q['start_date'][6:]}"
                if day not in days:
                    continue
                all_seen.add(day)
                if day not in indexed:
                    section = incomplete[day].setdefault(method, Counter())
                    section.update(receipts=1, raw_rows=receipt["rows"])
        totals[method] = dict(amounts)
    paths = [str(reader.file(reader.json(p["ref"])["files"]["coverage"])) for p in selected]
    unique = {}
    if paths:
        with duckdb.connect() as db:
            unique = dict(
                db.execute(
                    """select adjustment,count(distinct security_id) from read_parquet(?,union_by_name=true)
                   where status='accepted' group by adjustment""",
                    [paths],
                ).fetchall()
            )
    return dict(
        accepted_unique_identities=unique,
        archived_by_method=totals,
        raw_only_days=dict(sorted(incomplete.items())),
        no_minute_receipt_days=len(days - all_seen - indexed),
    )


def historical_comparison(settings, folder):
    pointer = folder / "history_audit" / "current.json"
    if not pointer.exists():
        return None
    ref = json.loads(pointer.read_bytes())
    by_day = PublicationReader(settings).json(ref)["days"]
    pairs = []
    for left, right in (("2013-01-04", "2013-01-07"), ("2019-12-31", "2020-01-02")):
        groups = [
            {
                r["security_id"]: r
                for r in by_day[day]["checks"]["post"]["securities"]
                if r["status"] == "accepted"
            }
            for day in (left, right)
        ]
        differences = [
            abs(
                groups[1][k]["m_close"] / groups[0][k]["m_close"]
                - groups[1][k]["frozen_close_post"] / groups[0][k]["frozen_close_post"]
            )
            for k in groups[0].keys() & groups[1].keys()
        ]
        pairs.append(
            dict(
                left=left,
                right=right,
                matched=len(differences),
                max_return_error_basis_points=max(differences, default=0) * 10000 if differences else None,
            )
        )
    return dict(evidence=ref, pairs=pairs)


def verify_published(settings, start, end):
    from .minute_readback import verify_published as readback
    return readback(settings, start, end)


def historical_samples(settings, folder, plan):
    from .locking import exclusive_file_lock
    from .market_factor_store import update_pointer, write_object
    from .minute_job import Backfill
    from .minute_quality import QUALITY_SHA, load_comparison, measure, read_bars, receipt_files

    by_day = {}
    with exclusive_file_lock(settings.state / (KIND + ".lock"), timeout=0.5):
        audit = folder / "history_audit"
        (audit / "attempts").mkdir(parents=True, exist_ok=True)
        worker = Backfill(settings, audit, False)
        try:
            for day in ("2013-01-04", "2013-01-07", "2019-12-31", "2020-01-02"):
                source = plan["sources"][plan["days"][day]]
                worker.day = day
                frame = day_reference(settings, day, source)
                symbols = batches(frame, plan["batch_size"])[0]
                direct, _ = worker.request(DAILY_POST, parameters(DAILY_POST, symbols, day))
                checks = {}
                with duckdb.connect() as db:
                    db.register("day_ref", frame.loc[frame.stock_code.isin(symbols)])
                    load_comparison(db, receipt_files(settings, direct, DAILY_POST), day)
                    for adj, method in METHODS.items():
                        raw, failed = worker.request(method, parameters(method, symbols, day))
                        files = receipt_files(settings, raw, method)
                        read_bars(db, files, day)
                        measure(db, day, adj, failed, files.attrs["invalid_codes"])
                        cursor = db.execute(
                            """select stock_code,security_id,is_suspended,status,n,price_error,
                          m_open,m_high,m_low,m_close,ref_open,ref_high,ref_low,ref_close,
                          frozen_open_post,frozen_close_post,volume_error,amount_error from checked order by stock_code"""
                        )
                        values = [dict(zip((c[0] for c in cursor.description), r)) for r in cursor.fetchall()]
                        checks[adj] = dict(raw=raw, securities=values)
                by_day[day] = dict(
                    frozen_source=source,
                    universe=len(frame),
                    sample=len(symbols),
                    daily_comparison=direct,
                    checks=checks,
                )
        finally:
            worker.close()
        evidence = dict(scope="selected_frozen_batch_only", quality_sha256=QUALITY_SHA, days=by_day)
        ref = write_object(settings, audit / "records", evidence)
        update_pointer(audit / "current.json", ref)
    return dict(
        evidence=ref,
        counts={
            d: {adj: dict(Counter(r["status"] for r in c["securities"])) for adj, c in item["checks"].items()}
            for d, item in by_day.items()
        },
    )
