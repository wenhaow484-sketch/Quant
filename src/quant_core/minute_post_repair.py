"""Q-015: an isolated, single-request supplement to the frozen 2024-06-26 post partition."""

from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path

from .after_close_priority import minute_transfer_admission
from .config import within_root
from .infra.artifacts import file_reference, json_new, utc_now
from .infra.database import memory_database
from .infra.hashing import fingerprint, sha256
from .infra.parquet import quote
from .infra.publication import PublicationReader, write_object
from .locking import exclusive_file_lock
from .minute_catalog import partitions
from .minute_job import END, START, job_folder
from .minute_quality import (
    QUALITY_SHA, SUSPENDED, immutable_parquet, load_comparison, measure, read_bars, receipt_files,
)
from .minute_release_policy import valid_checkpoint
from .minute_source import (
    DAILY_POST, KIND, METHODS, PATHS, MinuteProvider, batches, cached_raw, day_reference,
    parameters, raw_folder, save_response,
)
from .provider import ProviderError
from .request_control import RequestController, quota_module

DAY = "2024-06-26"
METHOD = METHODS["post"]
# Pin both the original release and the complete business request. No caller-supplied scope.
PARENT_SHA = "1d1038b935225d53de8c786a5df6fca6278df53c61ccea0dbb30f1f214697c2d"
REQUEST_KEY = "2ca47b09a8a9447029c0d374386fd6cc8c255cda2e2e54a53ecf17ba42c705e9"


def _scope(settings, folder, reader):
    part, = partitions(settings, DAY, DAY)
    if part["ref"]["sha256"] != PARENT_SHA:
        raise ValueError("post_repair_parent_changed")
    old = reader.json(part["ref"])
    inputs = old["inputs"]
    checkpoint = file_reference(settings, folder / "days" / (DAY + ".json"))
    saved = reader.json(checkpoint)
    plan = reader.json(saved["plan"])
    if (saved["plan"] != json.loads((folder / "plan.json").read_bytes())
            or saved["publication"] != part["ref"] or not valid_checkpoint(saved, old)
            or plan["sources"][plan["days"][DAY]] != inputs["source"]
            or plan["batch_size"] != 512 or plan["methods"] != METHODS
            or old["trade_date"] != DAY or inputs["day"] != DAY
            or old["version"] != part["version"] or fingerprint(inputs) != old["version"]
            or old["statistics"] != part["statistics"]):
        raise ValueError("post_repair_frozen_source_mismatch")
    reader.file(inputs["source"]["daily"])
    roster = day_reference(settings, DAY, inputs["source"])
    codes = inputs["failed"]["post"]
    params = parameters(METHOD, codes, DAY)
    if (len(codes) != 16 or fingerprint([METHOD, params]) != REQUEST_KEY
            or batches(roster, 512)[0] != codes):
        raise ValueError("post_repair_request_mismatch")
    target = roster[roster.stock_code.isin(codes)].copy()
    attempts = file_reference(settings, folder / "attempts" / (REQUEST_KEY + ".json"))
    failures = reader.json(attempts)
    if not failures or any(f["category"] != "network_or_timeout" or f["response_body_bytes"] for f in failures):
        raise ValueError("post_repair_prior_attempts_changed")
    with memory_database() as db:
        db.register("target", target)
        covered = db.execute("""
            select stock_code, security_id, is_suspended, status, request_failed, n
            from read_parquet(?) where adjustment='post'
            and (stock_code in (select stock_code from target) or request_failed or status='request_failed')
            order by stock_code""", [str(reader.file(old["files"]["coverage"]))]).fetchall()
        already = db.execute("""select count(*) from read_parquet(?) join target using(stock_code)""",
                             [str(reader.file(old["files"]["post"]))]).fetchall()[0][0]
    expected = [(r.stock_code, r.security_id, r.is_suspended, "request_failed", True, None)
                for r in target.itertuples()]
    if (already or covered != expected or target.identity_warning.any()
            or len(target) != 16 or target.is_suspended.sum() != 2):
        raise ValueError("post_repair_not_exactly_missing")
    sdk = reader.json(inputs["daily_post"][0])
    reader_hash = sdk["reader_sha256"]
    for ref in inputs["daily_post"]:
        daily = reader.json(ref)
        if (daily["method"] != DAILY_POST or daily["sdk_version"] != "1.0.4"
                or daily["reader_sha256"] != reader_hash):
            raise ValueError("post_repair_incompatible_comparison")
        reader.file(daily["data"])
        reader.file(daily["wire"])
    evidence = dict(day=DAY, parent=part["ref"], plan=saved["plan"], checkpoint=checkpoint, attempts=attempts,
                    previous_failures=len(failures), expected_day=len(roster), requested=len(target),
                    suspended=int(target.is_suspended.sum()), method=METHOD, params=params, request_key=REQUEST_KEY,
                    reader_sha256=reader_hash, quality_sha256=QUALITY_SHA, repair_sha256=sha256(Path(__file__)))
    return evidence, target, inputs["daily_post"]


def _existing(settings, staging, params):
    """An overlapping split or incomplete receipt requires review, never blind retransmission."""
    refs = []
    for location in (settings, staging):
        exact = raw_folder(location, METHOD, params)
        for path in exact.parent.glob("*/receipt.json"):
            if path.parent == exact:
                continue
            request = json.loads(path.read_bytes())["params"]
            if (request["start_date"] <= params["start_date"] <= request["end_date"]
                    and set(params["symbol"]).intersection(request["symbol"])):
                raise ValueError("post_repair_overlapping_receipt")
        ref = cached_raw(location, METHOD, params)
        if ref:
            refs.append(ref)
        elif exact.exists() and any(exact.iterdir()):
            raise ValueError("post_repair_unverified_partial_response")
    if len(refs) > 1:
        raise ValueError("post_repair_multiple_receipts")
    return refs[0] if refs else None


def _check_close(settings):
    for lock in (settings.state / "after_close.lock", settings.reports / "closing_update_v1" / "update.lock"):
        if lock.is_file():
            with exclusive_file_lock(lock):
                pass


def _fetch(settings, staging, evidence):
    _check_close(settings)
    permit = minute_transfer_admission(settings)
    if not permit["ready"]:
        return None, dict(phase="waiting_for_close", admission=permit)
    until = datetime.fromisoformat(permit["until"])
    if until.utcoffset() is None:
        raise ValueError("post_repair_invalid_admission")
    # Same account ledger and deadline as history, including the 512 MiB closing reserve.
    control = RequestController(settings, admission_until=until.timestamp())
    if control.clock() >= control.admission_until or not control.market_request_fits_today(quota_module(METHOD)):
        return None, dict(phase="waiting_for_quota_or_window", admission=permit)
    provider = MinuteProvider(staging)
    provider._control = control
    provider.max_calls = 1
    record = dict(inputs=evidence, admission=permit, started_at=utc_now())
    try:
        _check_close(settings)
        with provider:
            if provider.meta["source_hashes"]["readers/market_reader.py"] != evidence["reader_sha256"]:
                raise ValueError("post_repair_reader_changed")
            _check_close(settings)
            ref = save_response(staging, provider, METHOD, evidence["params"])
        record["receipt"] = ref
    except Exception as exc:
        record["category"] = exc.category if isinstance(exc, ProviderError) else type(exc).__name__
        raise
    finally:
        record.update(ended_at=utc_now(), transfers=provider.transfer_metrics())
        write_object(settings, staging.raw / "attempts", record)
    return ref, None


def _readback(db, path, query):
    different = db.execute(f"""
        with proposed as ({query}), saved as (select * from read_parquet(?, hive_partitioning=false))
        select count(*) from ((select * from proposed except all select * from saved)
                    union all (select * from saved except all select * from proposed))
        """, [str(path)]).fetchall()[0][0]
    if different:
        raise ValueError("post_repair_readback_mismatch")


def _candidate(settings, root, reader, evidence, target, comparisons, receipt, write):
    rec = reader.json(receipt)
    wire = reader.file(rec["wire"])
    reader.file(rec["data"])
    if (rec["method"] != METHOD or rec["params"] != evidence["params"]
            or rec["sdk_version"] != "1.0.4" or rec["response"]["http_status"] != 200
            or rec["reader_sha256"] != evidence["reader_sha256"]
            or rec["gateway"] not in {"https://pandadata.pandaaiquant.com", "https://pandadata.pandaaiquant.com:443"}
            or str(rec["response"].get("sdk_code")) not in ("0", "200", "None")
            or not rec["response"]["endpoint"].endswith(PATHS[METHOD])
            or rec["metrics"]["http_calls"] != 1 or rec["wire_bytes"] != wire.stat().st_size
            or rec["wire_bytes"] != rec["metrics"]["response_body_bytes"] or rec["missing_fields"]):
        raise ValueError("post_repair_invalid_response")
    inputs = dict(evidence, receipt=receipt, daily_post=comparisons)
    version = fingerprint(inputs)
    directory = root / DAY / version
    manifest = directory / "manifest.json"
    # The post-adjusted native quantity is fractional. Aggregate one stable
    # (security, minute) sequence or parallel reductions can differ by one ULP.
    with memory_database(threads=1) as db:
        db.register("day_ref", target)
        load_comparison(db, receipt_files(settings, comparisons, DAILY_POST), DAY)
        read_bars(db, receipt_files(settings, [receipt], METHOD), DAY)
        db.execute("create or replace temp table bars as select * from bars order by stock_code, bar_time").fetchall()
        count, bad = db.execute("select count(*), countif(not batch_ok) from bars").fetchall()[0]
        if count != rec["rows"] or bad:
            raise ValueError("post_repair_unexpected_response_membership")
        measure(db, DAY, "post", ())
        counts = dict(db.execute("select status,count(*) from checked group by status").fetchall())
        accepted = counts.get("accepted", 0)
        unresolved = len(target) - accepted - sum(counts.get(k, 0) for k in SUSPENDED)
        queries = {
            "coverage": f"""select *, 'request_failed' previous_status, {quote(version)} as version
                            from checked order by stock_code""",
            "post": f"""select c.security_id,b.stock_code,c.trade_date,b.bar_time,c.adjustment,c.frequency,
                       {quote(version)} as version,b.open,b.high,b.low,b.close,b.volume_native,b.amount_native,
                       cast(b.num_trades as bigint) num_trades, null::double volume_shares, null::double amount_cny
                       from bars b join checked c using(stock_code) where c.status='accepted'
                       order by c.security_id,b.bar_time""",
        }
        rows, keys = db.execute(f"""select count(*), count(distinct (security_id,bar_time))
                                    from ({queries["post"]})""").fetchall()[0]
        if sum(counts.values()) != len(target) or rows != keys or rows != 240 * accepted:
            raise ValueError("post_repair_candidate_grain")
        summary = dict(version=version, coverage=counts, raw_rows=count, accepted_rows=rows,
                       unresolved=unresolved, official=False)
        doc = dict(inputs=inputs, **summary)
        if manifest.is_file():
            saved = reader.json(file_reference(settings, manifest))
            if saved != dict(doc, files=saved["files"]):
                raise ValueError("post_repair_candidate_conflict")
            files = saved["files"]
        elif write:
            directory.mkdir(parents=True, exist_ok=True)
            files = {k: file_reference(settings, immutable_parquet(db, q, directory / (k + ".parquet")))
                     for k, q in queries.items()}
        else:
            return dict(summary, phase="receipt_checked" if not unresolved else "needs_review")
        for k, query in queries.items():
            _readback(db, reader.file(files[k]), query)
    reader.confirm_unchanged()
    if [p["ref"] for p in partitions(settings, DAY, DAY)] != [evidence["parent"]]:
        raise ValueError("post_repair_parent_changed")
    if write and not manifest.exists():
        json_new(manifest, dict(doc, files=files))
    return dict(summary, candidate=file_reference(settings, manifest),
                phase="candidate_verified" if not unresolved else "needs_review")


def repair(settings, *, write=False, local_only=False):
    """Read-only by default. No catalog publication, no day checkpoint update, no retries."""
    folder = job_folder(settings, START, END, 512)
    if write is True:
        with (exclusive_file_lock(folder / "supervisor.lock"),
              exclusive_file_lock(settings.state / (KIND + ".lock"))):
            return _run(settings, folder, True, local_only)
    return _run(settings, folder, False, True)


def _run(settings, folder, write, local_only):
    reader = PublicationReader(settings)
    evidence, target, comparisons = _scope(settings, folder, reader)
    # Route even the SDK decoder's temporary and failed wire files away from the original Raw.
    staging = replace(settings, raw=within_root(settings.reports, "minute_post_repair"))
    receipt = _existing(settings, staging, evidence["params"])
    report = dict(evidence, reused=bool(receipt), official=False)
    if not receipt:
        if not write:
            return dict(report, phase="missing_receipt", planned_business_calls=1)
        if local_only:
            return dict(report, phase="local_receipt_required", planned_business_calls=0)
        receipt, blocked = _fetch(settings, staging, evidence)
        if blocked:
            return report | blocked
    result = _candidate(settings, staging.raw, reader, evidence, target, comparisons, receipt, write)
    return dict(report, receipt=receipt) | result
