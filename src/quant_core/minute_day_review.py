"""Evidence only. Preserve both original sources, the selected boundaries and all snapshot points."""

from contextlib import nullcontext
from pathlib import Path
import re

import pandas as pd

from . import minute_day_review_source as source, minute_day_review_checks as checks
from .config import within_root
from .infra.artifacts import file_reference, json_new, utc_now
from .infra.database import memory_database
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader
from .minute_quality import immutable_parquet
from .minute_replay_rules import for_receipt
from .minute_source import KIND

CONTRACT = "minute-day-evidence-v1"
FOLDER = KIND + "/day_review_v1"
TABLES = {
    "coverage": "stock_code",
    "observations": "stock_code,bar_time",
    "snapshots": "stock_code,snapshot_time",
}
CLOCKS = {
    "bar_time",
    "snapshot_time",
    "first_active_label",
    "selected_for",
    "last_snapshot_before_boundary",
    "first_snapshot_after_boundary",
}


def _rules():
    paths = [Path(f) for f in (__file__, source.__file__, checks.__file__, source.parent.__file__)]
    return {p.name: sha256(p) for p in paths}


def _stage(db, records, version):
    if [r[0] for r in records] != list(source.CODES):
        raise ValueError("day_review_wrong_cases")
    tables = {name: [] for name in TABLES}
    summary = []
    for case in records:
        cov, rows, ticks, brief = checks.inspect(*case)
        tables["coverage"].append(cov)
        tables["observations"].extend(rows)
        tables["snapshots"].extend(ticks)
        summary.append(brief)
    for name, keys in TABLES.items():
        frame = pd.DataFrame(tables[name])
        frame["version"] = version
        fields = []
        for k in frame.columns:
            if k.endswith(("_cents", "_shares", "_seconds", "_volume", "_boundary")) and k not in CLOCKS:
                frame[k] = frame[k].astype("Int64")
            cast = "::TIMESTAMP" if k in CLOCKS else "::DATE" if k == "trade_date" else ""
            fields.append(f'"{k}"{cast} as "{k}"')
        db.register("incoming", frame)
        try:
            db.execute(
                f"create temp table {name} as select {','.join(fields)} from incoming order by {keys}"
            ).fetchall()
        finally:
            db.unregister("incoming")
        n, unique, bad = db.execute(
            f"""select count(*),count(distinct ({keys})),
              countif((research_ready=false and minute_eligible=false and execution_eligible=false and
                       replaces_minutes=false and version=?) is not true) from {name}""",
            [version],
        ).fetchall()[0]
        if n != unique or bad or n != len(frame):
            raise ValueError("day_review_key_or_permission_changed")
    return dict(rows={k: len(v) for k, v in tables.items()}, cases=summary, eligible_minutes=0)


def _compare(db, name, path):
    original = f"select * from {name}"
    actual = "select * from read_parquet(?,hive_partitioning=false)"
    if (
        db.execute("describe " + original).fetchall()
        != db.execute("describe " + actual, [str(path)]).fetchall()
    ):
        raise ValueError("day_review_schema_mismatch")
    delta = db.execute(
        f"""with saved as ({actual}), expected as ({original}),
           changes as ((from saved except all from expected) union all (from expected except all from saved))
           select count(*) from changes""",
        [str(path)],
    ).fetchall()[0][0]
    if delta:
        raise ValueError("day_review_row_mismatch:" + name)


def _publish(settings, db, folder, base, confirm, write, digest):
    path = within_root(folder, "manifest.json")
    reader = PublicationReader(settings)
    exists = path.exists()
    if digest or exists:
        ref = file_reference(settings, path)
        if digest and ref["sha256"] != digest:
            raise ValueError("day_review_manifest_hash_mismatch")
        saved = reader.json(ref)
        checksum = saved.pop("payload_sha256")
        files = saved["files"]
        published = source.stamp(saved["published_at"])
        if (
            checksum != fingerprint(saved)
            or set(files) != set(TABLES)
            or saved != base | dict(published_at=saved["published_at"], files=files)
            or not source.stamp(base["last_received_at"]) <= published <= source.stamp(utc_now())
        ):
            raise ValueError("day_review_invalid_manifest")
    elif not write:
        confirm()
        return dict(status="plan")
    else:
        folder.mkdir(parents=True, exist_ok=True)
        files = {}
        for name, keys in TABLES.items():
            target = immutable_parquet(
                db, f"select * from {name} order by {keys}", folder / (name + ".parquet")
            )
            files[name] = file_reference(settings, target)
    for name, f in files.items():
        target = reader.file(f)
        if target != folder / (name + "-" + f["sha256"] + ".parquet"):
            raise ValueError("day_review_unbound_output")
        _compare(db, name, target)

    def check():
        confirm()
        reader.confirm_unchanged()

    if exists:
        check()
        return dict(status="verified" if digest else "existing", manifest=ref)
    doc = base | dict(files=files, published_at=utc_now())
    final = doc | dict(payload_sha256=fingerprint(doc))
    json_new(path, final, before_publish=check)
    ref = file_reference(settings, path)
    if reader.json(ref) != final:
        raise ValueError("day_review_manifest_readback")
    return dict(status="published", manifest=ref)


def run(settings, *, write=False, manifest_sha256=None):
    if type(write) is not bool or (
        manifest_sha256 is not None
        and (
            write or not isinstance(manifest_sha256, str) or not re.fullmatch("[a-f0-9]{64}", manifest_sha256)
        )
    ):
        raise ValueError("invalid_day_review_operation")
    root = within_root(settings.reports, FOLDER)
    lock = exclusive_file_lock(within_root(root, "writer.lock")) if write else nullcontext()
    with lock, memory_database(threads=1) as db:
        rules = _rules()
        inputs, records, recheck = source.load(settings, db)
        inputs.update(contract=CONTRACT, rules=for_receipt(rules, manifest_sha256))
        if manifest_sha256 and "snapshot_rules" in inputs:
            inputs["snapshot_rules"] = for_receipt(inputs["snapshot_rules"], manifest_sha256)
        version = fingerprint(inputs)
        summary = _stage(db, records, version)
        base = dict(
            version=version,
            inputs=inputs,
            summary=summary,
            trade_date=source.DAY,
            historical_only=True,
            original_status="disputed",
            strict_close_unchanged=True,
            original_adjustment="plain",
            bar_timezone="Asia/Shanghai",
            volume_unit="shares",
            amount_unit="CNY",
            snapshot_rule="cumulative_open_high_low_and_latest_not_minute_extrema",
            endpoint_rule="last_before_label_except_inclusive_1500_only_for_selected_windows",
            amount_rule="unchanged_sources_observed_cumulative_bound_only_no_rounding_direction",
            price_rule="original_displays_only_no_inferred_trade_price_or_execution",
            count_rule="panda_native_minutes_independent_daily_count_only",
            last_received_at=records[-1][-1]["snapshot_received_at"],
            **checks.POLICY,
        )

        def confirm():
            recheck()
            if rules != _rules():
                raise ValueError("day_review_rules_changed")

        result = _publish(settings, db, within_root(root, version), base, confirm, write, manifest_sha256)
    return {k: v for k, v in base.items() if k != "inputs"} | result
