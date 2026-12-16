"""Independent reconciliation of unadjusted minute highs/lows, integer shares and traded money."""

from contextlib import nullcontext
from pathlib import Path
import re

from .config import within_root
from .infra.artifacts import file_reference, json_new
from .infra.database import memory_database
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader
from .minute_quality import immutable_parquet
from .minute_source import KIND

RANGE = "120eba47de6980dafebe490ca86e640caab23689764e98f6dfa1d20d70644c6c"
SUPPLEMENT = {"path":"reports/stock_minute_v1/matched_v1/ab0676f8a4dbbffce02a8a131311ba0f467ecba8959c60f94a48b1f6b2c6191f/manifest.json","sha256":"4f57d5db330e4e1b836a10a142895a889e193edf29f8291056add4aa2fb805a4"}
CONTRACT = "minute-amount-bounds-v1"
FLAGS = dict(historical_only=True, executable=False, research_ready=False, replaces_minutes=False)
FOLDER = KIND + "/amount_bounds_v1"
TABLE = """
create or replace temp table checks as
with base as (
 select trade_date, stock_code, security_id, bar_time, version,
        round(low * 100)::bigint lo, round(high * 100)::bigint hi,
        round(amount_cny * 100)::bigint cents, volume_shares::bigint shares,
        (volume_shares is null and amount_cny is null) as unverified,
        (trade_date = bar_time::date and frequency='1m' and adjustment='plain'
         and version=? and (? is null or trade_date=cast(? as date))
         and stock_code is not null and security_id is not null and bar_time is not null
         and (unverified or (volume_shares >= 0 and volume_shares=trunc(volume_shares)
         and amount_cny >= 0 and abs(amount_cny*100 - cents) < 0.00001
         and (shares=0 or (abs(low*100-lo)<0.00001 and abs(high*100-hi)<0.00001
              and lo>0 and hi>=lo))))) is true valid
 from read_parquet(?,hive_partitioning=false)
)
select *, case when unverified then null when shares=0 then cents
               when cents < lo * shares then cents-lo*shares
               when cents > hi * shares then cents-hi*shares else 0 end as delta
from base
"""
DIFFERENCES = """
select trade_date,stock_code,security_id,bar_time,version,
       lo as low_fen,hi as high_fen,shares,cents as amount_fen,delta as delta_fen,
       case when unverified then 'units_unverified' when shares=0 then 'money_without_shares'
            when delta>0 then 'above_high' else 'below_low' end as reason
from checks where unverified or delta<>0 order by trade_date,stock_code,bar_time
"""


def _sources(reader):
    anchor = dict(path=f"reports/{KIND}/conflicts_v1/ranges/{RANGE}.json", sha256=RANGE)
    report = reader.json(anchor)
    dates = [p["day"] for p in report["days"]]
    if (report["contract"] != "minute-conflicts-v1" or report["next_day"] is not None
            or dates != sorted(set(dates)) or len(dates) != report["registered_days"]
            or len(dates) != report["reviewed_days"] or not dates):
        raise ValueError("bounds_scope_incomplete")
    records = []
    for p in report["days"]:
        obj = reader.json(p["source"])
        stats = obj["statistics"]["plain"]
        if (obj["version"] != fingerprint(obj["inputs"]) or obj["trade_date"] != p["day"]
                or obj["inputs"]["day"] != p["day"] or stats["rows"] != 240 * stats["securities"]
                or stats["shares_verified"] != stats["cny_verified"]):
            raise ValueError("bounds_day_mismatch")
        records.append(dict(name=p["day"], day=p["day"], source=p["source"], version=obj["version"],
                            file=obj["files"]["plain"], rows=stats["rows"],
                            unknown=240 * (stats["securities"] - stats["shares_verified"])))
    matched = reader.json(SUPPLEMENT)
    check = matched.pop("payload_sha256")
    if (check != fingerprint(matched) or matched["version"] != fingerprint(matched["inputs"])
            or matched["inputs"]["contract"] != "minute-matched-ordinary-v1"
            or any(matched[k] is not v for k, v in FLAGS.items())
            or matched["summary"]["overlap"] or matched["summary"]["rows"] !=
            240 * matched["summary"]["decisions"]["matched"]):
        raise ValueError("bounds_supplement_mismatch")
    records.append(dict(name="supplement", day=None, source=SUPPLEMENT, version=matched["version"],
                        file=matched["files"]["plain"], rows=matched["summary"]["rows"], unknown=0))
    inputs = dict(contract=CONTRACT, implementation=sha256(Path(__file__)), anchor=anchor,
                  supplement=SUPPLEMENT, source_hash=fingerprint(records),
                  unit="fen", interval="low_times_shares_to_high_times_shares",
                  sign="negative_below_positive_above", separate_above_fen=100)
    return inputs, records


def _measure(db, path, source):
    day = source["day"]
    db.execute(TABLE, [source["version"], day, day, str(path)])
    stats = db.execute("""
        with groups as (
          select trade_date,stock_code, count(*) n, count(distinct bar_time) slots,
                 countif(not valid or ((delta is null) != unverified)) bad, countif(unverified) absent,
                 count(*) filter(where shares>0) active, count(*) filter(where shares=0 and cents!=0) empty_money,
                 count(*) filter(where shares>0 and cents=0) active_no_money,
                 count(*) filter(where delta!=0) outside_rows,
                 count(*) filter(where shares>0 and abs(delta)>100) large,
                 count(*) filter(where shares>0 and delta < -100) below,
                 count(*) filter(where shares>0 and delta > 100) above,
                 count(*) filter(where shares>0 and abs(delta)>100 and hi=lo) flat,
                 max(abs(delta)) worst
          from checks group by trade_date,stock_code
        )
        select sum(n) as total, sum(active) as active, sum(empty_money) as zero_volume_money,
               sum(absent) as unknown_units, countif(absent=240) as sessions_unknown,
               sum(outside_rows+absent) as ledger_rows,
               sum(active_no_money) as active_no_money, sum(outside_rows) as differences,
               sum(large) as over_yuan, sum(below) as below, sum(above) as above, sum(flat) as flat,
               count(*) as sessions, countif(large>0) as sessions_over_yuan,
               countif(active>0) as sessions_active, max(worst) as max_gap_fen,
               sum(bad) as invalid, countif(n!=240 or n!=slots) as incomplete
        from groups""")
    result = dict(zip((d[0] for d in stats.description), stats.fetchone(), strict=True))
    if (result["total"] != source["rows"] or result["invalid"] or result["incomplete"]
            or result["unknown_units"] != source["unknown"] or result["sessions_unknown"] * 240 != source["unknown"]
            or result["over_yuan"] != result["below"] + result["above"]):
        raise ValueError("bounds_invalid_or_incomplete_input:" + source["name"])
    return result


def _compare(db, path):
    # Compare every value and the two lengths. A padded trailing null record also fails.
    actual = "select * from read_parquet(?,hive_partitioning=false)"
    expected = db.execute("describe " + DIFFERENCES).fetchall()
    if db.execute("describe " + actual, [str(path)]).fetchall() != expected:
        raise ValueError("bounds_readback_schema")
    checks = " or ".join(f'p."{col[0]}" is distinct from q."{col[0]}"' for col in expected)
    bad = db.execute(f"""with p as ({DIFFERENCES}),q as ({actual})
        select count(*) from p positional join q where p.version is null or q.version is null or {checks}""",
                     [str(path)]).fetchone()[0]
    if bad:
        raise ValueError("bounds_readback_mismatch")


def _one(settings, db, directory, source, version, write):
    reader = PublicationReader(settings)
    stats = _measure(db, reader.file(source["file"]), source)
    folder = within_root(directory, source["name"])
    path = folder / "check.json"
    base = dict(source=source, version=version, stats=stats, **FLAGS)
    existing = path.exists()
    if not existing:
        if not write:
            raise ValueError("bounds_missing_day")
        folder.mkdir(parents=True, exist_ok=True)
        data = file_reference(settings, immutable_parquet(db, DIFFERENCES, folder / "diff.parquet"))
        _compare(db, reader.file(data))
        json_new(path, base | dict(data=data), before_publish=reader.confirm_unchanged)
    ref = file_reference(settings, path)
    actual = reader.json(ref)
    data = actual["data"]
    if actual != base | dict(data=data) or reader.file(data) != folder / ("diff-" + data["sha256"] + ".parquet"):
        raise ValueError("bounds_checkpoint_changed")
    if existing:
        _compare(db, reader.file(data))
    reader.confirm_unchanged()
    return dict(name=source["name"], receipt=ref, stats=stats)


def _aggregate(parts):
    counts = [p["stats"] for p in parts]
    result = {k: sum(v[k] for v in counts) for k in counts[0] if k != "max_gap_fen"}
    result["max_gap_fen"] = max((v["max_gap_fen"] for v in counts if v["max_gap_fen"] is not None), default=None)
    return result


def _publish(settings, folder, base, write, digest, before):
    path = folder / "manifest.json"
    if write and not path.exists():
        json_new(path, base | dict(payload_sha256=fingerprint(base)), before_publish=before)
    ref = file_reference(settings, path)
    actual = PublicationReader(settings).json(ref)
    if (digest and digest != ref["sha256"]) or actual != base | dict(payload_sha256=fingerprint(base)):
        raise ValueError("bounds_release_changed")
    before()
    return ref


def run(settings, *, write=False, manifest_sha256=None):
    if type(write) is not bool or (manifest_sha256 is not None and (
            write or not isinstance(manifest_sha256, str) or not re.fullmatch("[0-9a-f]{64}", manifest_sha256))):
        raise ValueError("invalid_bounds_operation")
    root = within_root(settings.reports, FOLDER)
    with exclusive_file_lock(root / "writer.lock") if write else nullcontext():
        reader = PublicationReader(settings)
        inputs, sources = _sources(reader)
        version = fingerprint(inputs)
        directory = within_root(root, version)
        info = dict(inputs=inputs, version=version, start=sources[0]["day"], through=sources[-2]["day"],
                    days=len(sources)-1, plain_rows=sum(e["rows"] for e in sources[:-1]),
                    separate_rows=sources[-1]["rows"], **FLAGS)

        def confirm():
            if inputs["implementation"] != sha256(Path(__file__)):
                raise ValueError("bounds_program_changed")
            reader.confirm_unchanged()

        if not write and manifest_sha256 is None:
            confirm()
            return info | dict(status="plan")
        if manifest_sha256 and sha256(directory / "manifest.json") != manifest_sha256:
            raise ValueError("bounds_manifest_digest_mismatch")
        with memory_database(threads=1, memory_limit="768MB") as db:
            parts = [_one(settings, db, directory, src, version, write) for src in sources]
        # Never combine data with different approval status into a single denominator.
        summary = dict(plain=_aggregate(parts[:-1]), latest=parts[-2]["stats"], supplement=parts[-1]["stats"])
        data = info | dict(parts=parts, summary=summary)
        ref = _publish(settings, directory, data, write, manifest_sha256, confirm)
        return info | dict(summary=summary, manifest=ref, status="published" if write else "verified")
