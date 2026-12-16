"""Fixed, historical ordinary-minute supplement. No catalog writes, pointer updates or admission."""

from contextlib import nullcontext
from pathlib import Path
import re

from . import minute_matched_replay as replay, minute_matched_tables as tables
from .config import within_root
from .infra.artifacts import file_reference, json_new, utc_now
from .infra.database import memory_database
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader
from .minute_quality import immutable_parquet
from .minute_source import KIND

CONTRACT = "minute-matched-ordinary-v1"
FOLDER = KIND + "/matched_v1"


def _rules():
    files = [Path(p) for p in (__file__, replay.__file__, tables.__file__)]
    return {p.name: sha256(p) for p in files}


def _query(name):
    if name not in tables.TABLES:
        raise ValueError("unknown_matched_table")
    keys = "trade_date,stock_code" + ("" if name == "coverage" else ",bar_time")
    return f"select * from {name} order by {keys}"


def _readback(db, path, name):
    # Single-threaded COPY and read preserve the physical stream. Compare every column including nulls.
    query = _query(name)
    actual = "select * from read_parquet(?,hive_partitioning=false)"
    cols = db.execute("describe " + query).fetchall()
    if db.execute("describe " + actual, [str(path)]).fetchall() != cols:
        raise ValueError("matched_schema_changed")
    predicates = " or ".join(f'p."{c[0]}" is distinct from q."{c[0]}"' for c in cols)
    different = db.execute(
        f"""with p as ({query}), q as ({actual})
              select count(*) from p positional join q where p.version is null or q.version is null or {predicates}""",
        [str(path)],
    ).fetchone()[0]
    if different:
        raise ValueError("matched_readback_mismatch:" + name)


def _check_files(settings, db, folder, files):
    reader = PublicationReader(settings)
    if set(files) != set(tables.TABLES):
        raise ValueError("wrong_matched_files")
    for name in tables.TABLES:
        ref = files[name]
        path = reader.file(ref)
        if path != folder / (name + "-" + ref["sha256"] + ".parquet"):
            raise ValueError("wrong_matched_output_path")
        _readback(db, path, name)
    reader.confirm_unchanged()


def _publish(settings, db, folder, base, confirm, write, digest):
    path = within_root(folder, "manifest.json")
    if digest or path.exists():
        ref = file_reference(settings, path)
        if digest and ref["sha256"] != digest:
            raise ValueError("wrong_matched_manifest_sha256")
        document = PublicationReader(settings).json(ref)
        checksum = document.pop("payload_sha256")
        published = replay.stamp(document["published_at"])
        if (
            fingerprint(document) != checksum
            or document != base | dict(files=document["files"], published_at=document["published_at"])
            or not replay.stamp(base["finished_comparison_at"]) <= published <= replay.stamp(utc_now())
        ):
            raise ValueError("changed_matched_manifest")
        _check_files(settings, db, folder, document["files"])
        confirm()
        if file_reference(settings, path) != ref:
            raise ValueError("matched_manifest_changed_during_read")
        return dict(status="verified" if digest else "existing", manifest=ref)
    if not write:
        confirm()
        return dict(status="plan")
    folder.mkdir(parents=True, exist_ok=True)
    files = {}
    for name in tables.TABLES:
        target = immutable_parquet(db, _query(name), folder / (name + ".parquet"))
        files[name] = file_reference(settings, target)
    _check_files(settings, db, folder, files)
    document = base | dict(files=files, published_at=utc_now())
    final = document | dict(payload_sha256=fingerprint(document))
    json_new(path, final, before_publish=confirm)
    ref = file_reference(settings, path)
    if PublicationReader(settings).json(ref) != final:
        raise ValueError("matched_manifest_readback")
    return dict(status="published", manifest=ref)


def run(settings, *, write=False, manifest_sha256=None):
    """A plan is read-only. Verification requires the detached SHA-256 of the published manifest."""
    if type(write) is not bool or (
        manifest_sha256 is not None and (write or not re.fullmatch("[a-f0-9]{64}", manifest_sha256))
    ):
        raise ValueError("invalid_matched_operation")
    root = within_root(settings.reports, FOLDER)
    with exclusive_file_lock(within_root(root, "writer.lock")) if write else nullcontext():
        rules = _rules()
        data, ref, report, old, recheck = replay.load(settings)
        inputs = dict(
            contract=CONTRACT,
            rules=rules,
            resolution=data["manifest"],
            resolution_version=replay.VERSION,
            intraday=ref,
            comparison_rules=report["rules"],
            scope=replay.SCOPE,
            registered_scope=data["scope"],
            comparison_summary=report["summary"],
        )
        version = fingerprint(inputs)
        folder = within_root(root, version)

        def confirm():
            recheck()
            if rules != _rules():
                raise ValueError("matched_rules_changed")

        with memory_database(threads=1, memory_limit="768MB") as db:
            rows = replay.replay(settings, db, data, report, old)
            summary = tables.stage(db, rows, version)
            base = dict(
                inputs=inputs,
                version=version,
                summary=summary,
                finished_comparison_at=report["finished_at"],
                historical_only=True,
                research_ready=False,
                executable=False,
                replaces_minutes=False,
                adjustment="plain",
                timezone="Asia/Shanghai",
                volume_unit="shares",
                amount_unit="CNY",
                amount_rule="original_panda_amount_no_redistribution",
                price_rule="display_original__ohlc_null_before_first_trade__traded_null_without_activity",
                count_rule="panda_minute_counts_with_independent_daily_total_only",
            )
            result = _publish(settings, db, folder, base, confirm, write, manifest_sha256)
        return base | result
