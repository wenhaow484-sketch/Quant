"""Publish post-adjusted minute prices from the validated daily factor and keep their uncertainty."""

from datetime import date
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from .infra.hashing import fingerprint
from .infra.artifacts import json_new, utc_now
from .infra.parquet import quote
from .infra.hashing import sha256
from .locking import exclusive_file_lock
from .infra.artifacts import file_reference
from .minute_catalog import DERIVED, DERIVED_LABEL, index_derived, partitions
from .minute_quality import immutable_parquet
from .minute_source import KIND, PRICE
from .infra.publication import PublicationReader


DATASET = "stock_minute_post_derived_v1"
METHOD = "short_grid"
CONTRACT = "daily-ohlc-shortest-decimal-4dp-v1"


def _inputs(settings, reader, day):
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError("invalid_derivation_date")
    source = partitions(settings, day, day)
    if len(source) != 1:
        raise ValueError("missing_published_minute_day")
    source_ref = source[0]["ref"]
    original = reader.json(source_ref)
    pointer = settings.reports / KIND / "rechecks" / day / "current.json"
    if not pointer.is_file():
        raise ValueError("no_verified_source_gap_for_date")
    note_ref = json.loads(pointer.read_bytes())
    note = reader.json(note_ref)
    if (
        note["status"] != "confirmed_empty_source"
        or note["partition"] != source_ref
        or note["adjustment"] != "post"
        or note["trade_date"] != day
        or original["statistics"]["post"]["raw_rows"]
    ):
        raise ValueError("source_is_not_the_verified_empty_post_day")
    trial_ref = note["factor_trial"]
    trial = reader.json(trial_ref)
    stats = trial["results"][day]
    if (
        trial["partitions"][day] != source_ref
        or not stats["rounded_daily"]
        or stats["no_six_factor_securities"]
        or "short_grid" in stats
        or stats["bars"] != original["statistics"]["plain"]["rows"]
        or stats["securities"] != original["statistics"]["plain"]["securities"]
    ):
        raise ValueError("incompatible_frozen_factor_trial")
    factor_ref = {
        "path": (Path(trial_ref["path"]).parent / "per_security.parquet").as_posix(),
        "sha256": trial["details_sha256"],
    }
    reader.file(factor_ref)
    inputs = dict(
        source=source_ref,
        source_gap=note.get("base_source_note", note_ref),
        factor_trial=trial_ref,
        factors=factor_ref,
        method=METHOD,
        contract=CONTRACT,
        builder_sha256=sha256(Path(__file__)),
    )
    reader.json(inputs["source_gap"])
    return original, inputs, stats


def _load_inputs(db, reader, original, factor_ref, day):
    coverage = str(reader.file(original["files"]["coverage"]))
    source = str(reader.file(original["files"]["plain"]))
    factors = str(reader.file(factor_ref))
    # ref_* in each coverage row are the pinned daily OHLC, including post daily on the minute-gap day.
    daily_fields = ", ".join(
        f"round(o.ref_{p}*100)::bigint x_{p},round(a.ref_{p}*10000)::bigint t_{p}" for p in PRICE
    )
    daily_grid = " and ".join(
        f"o.ref_{p}>0 and a.ref_{p}>0 and abs(o.ref_{p}-round(o.ref_{p},2))<1e-9 "
        f"and abs(a.ref_{p}-round(a.ref_{p},4))<1e-9"
        for p in PRICE
    )
    db.execute(
        f"""create temp table factors as
        select o.security_id,o.stock_code,{daily_fields},round(f.short_factor*1000000)::bigint sf,
          f.unique_prices,f.unique_bars,({daily_grid} and f.short_factor>0 and f.grid_candidate_count>=1
            and f.short_decimals between 0 and 6 and abs(f.short_factor-round(f.short_factor,6))<1e-10) valid
        from read_parquet(?) o join read_parquet(?) a using(security_id,stock_code,trade_date)
        join read_parquet(?) f on f.security_id=o.security_id and f.stock_code=o.stock_code and f.day=?
        where o.trade_date=? and o.adjustment='plain' and o.status='accepted' and a.adjustment='post'
          and a.status='vendor_no_rows'""",
        [coverage, coverage, factors, day, day],
    )
    # Use integer products for the half-tick test. Float division can move exact ties to the other side.
    fits = " and ".join(f"2*abs(x_{p}*sf-10000*t_{p})<=10000" for p in PRICE)
    n, ids, codes, valid = db.execute(
        f"""select count(*),count(distinct security_id),
        count(distinct stock_code),countif(valid and ({fits})) from factors"""
    ).fetchone()
    if (
        n != original["statistics"]["plain"]["securities"]
        or n != ids
        or n != codes
        or n != valid
        or not n
    ):
        raise ValueError("incomplete_or_incompatible_daily_factors")
    raw_fields = ", ".join(f"round({p}*100)::bigint c_{p}" for p in PRICE)
    raw_grid = " and ".join(f"{p}>0 and abs({p}-round({p},2))<1e-9" for p in PRICE)
    db.execute(
        f"""create temp table ordinary as select security_id,stock_code,trade_date,bar_time,frequency,
        {raw_fields},({raw_grid} and adjustment='plain' and frequency='1m'
        and trade_date=? and cast(bar_time as date)=trade_date) valid from read_parquet(?)""",
        [day, source],
    )
    count, good = db.execute("select count(*),countif(valid) from ordinary").fetchone()
    if count != good or count != original["statistics"]["plain"]["rows"]:
        raise ValueError("unexpected_ordinary_minutes")


def _output_query(version):
    ranges = []
    cols = []
    for p in PRICE:
        x = "c_" + p
        anchors = " ".join(f"when {x}=x_{k} then t_{k}" for k in PRICE)
        # Integer bounds intersect all four daily quotes and allow either rounding rule at a half tick.
        lower = "greatest(" + ",".join(f"(({x}*(2*t_{k}-1)+x_{k}-1)//(2*x_{k}))" for k in PRICE) + ")"
        upper = "least(" + ",".join(f"(({x}*(2*t_{k}+1)+x_{k})//(2*x_{k}))" for k in PRICE) + ")"
        ranges.append(f"case {anchors} end anchor_{p}")
        for expression, suffix in (
            ((f"(2*{x}*sf+10000)//20000"), ""),
            (lower, "_lower"),
            (upper, "_upper"),
        ):
            ranges.append(f"coalesce(anchor_{p},{expression}) as tick_{p+suffix}")
            cols.append(f"cast(tick_{p+suffix}*0.0001 as decimal(18,4)) as {p+suffix}")
        cols.append(f"(tick_{p}_lower=tick_{p}_upper) as {p}_is_unique")
    return f"""with joined as (
        select b.*,f.* exclude(security_id,stock_code) from ordinary b join factors f using(security_id,stock_code)
        order by b.security_id,b.bar_time
    ), ticks as (select security_id,stock_code,trade_date,bar_time,frequency,sf,{','.join(ranges)} from joined)
    select security_id,stock_code,trade_date,bar_time,frequency,
        {quote(DERIVED)} as adjustment,{quote(DERIVED_LABEL)} as price_source,{quote(version)} as version,
        cast(sf*0.000001 as decimal(18,6)) as adjustment_factor,{','.join(cols)} from ticks"""


def _readback(db, path, version, expected):
    db.execute(
        "create temp view published as select * from read_parquet("
        + quote(str(path))
        + ",hive_partitioning=false)"
    )
    per_field = ", ".join(f"countif({p}_is_unique)" for p in PRICE)
    all_unique = " and ".join(f"{p}_is_unique" for p in PRICE)
    valid = " and ".join(
        f"{p} between {p}_lower and {p}_upper and {p}_is_unique=({p}_lower={p}_upper) "
        f"and {p}_upper-{p}_lower between 0 and 0.0001"
        for p in PRICE
    )
    bars, ids, keys, good, complete, *unique = db.execute(
        f"""select count(*),count(distinct security_id),
        count(distinct (security_id,trade_date,bar_time)),countif(({valid}) and adjustment=?
          and price_source=? and version=? and frequency='1m' and low>0 and low<=least(open,close)
          and high>=greatest(open,close)),countif({all_unique}),{per_field} from published""",
        [DERIVED, DERIVED_LABEL, version],
    ).fetchone()
    if (
        bars != expected["bars"]
        or ids != expected["securities"]
        or keys != bars
        or good != bars
        or complete != expected["unique_bars"]
        or sum(unique) != expected["unique_prices"]
    ):
        raise ValueError("derived_minute_counts_or_prices_failed_readback")
    unmatched = db.execute(
        """select count(*) from ordinary o full join published p
        using(security_id,stock_code,trade_date,bar_time,frequency)
        where o.bar_time is null or p.bar_time is null"""
    ).fetchone()[0]
    ticks = ",".join(
        f"(10000*{agg})::bigint as day_{p}"
        for p, agg in (
            ("open", "first(open order by bar_time)"),
            ("high", "max(high)"),
            ("low", "min(low)"),
            ("close", "last(close order by bar_time)"),
        )
    )
    exact_daily = " and ".join(f"day_{p}=t_{p}" for p in PRICE)
    per_stock_unique = " + ".join(f"cast({p}_is_unique as integer)" for p in PRICE)
    bad_stocks = db.execute(
        f"""with grouped as (select security_id,stock_code,{ticks},count(*) n,
        sum({per_stock_unique}) prices,countif({all_unique}) full_bars,
        min(adjustment_factor) min_factor,max(adjustment_factor) max_factor
        from published group by security_id,stock_code)
        select count(*) from grouped full join factors using(security_id,stock_code) where
        not coalesce(n=240 and ({exact_daily}) and prices=unique_prices and full_bars=unique_bars
          and min_factor=max_factor and min_factor*1000000=sf,false)"""
    ).fetchone()[0]
    if unmatched or bad_stocks:
        raise ValueError("derived_minute_keys_daily_ohlc_or_stock_flags_differ")
    return dict(
        rows=bars,
        securities=ids,
        unique_ohlc_bars=complete,
        other_bars=bars - complete,
        unique_prices=sum(unique),
        estimated_prices=4 * bars - sum(unique),
        by_field={p: dict(unique=n, estimated=bars - n) for p, n in zip(PRICE, unique)},
        excluded_suspended=expected["suspended"],
        universe=expected["universe"],
    )


def publish_derived(settings, day):
    reader = PublicationReader(settings)
    original, inputs, expected = _inputs(settings, reader, day)
    version = fingerprint(inputs)
    folder = settings.core / DATASET / day[:7] / day / version
    with exclusive_file_lock(settings.state / (DATASET + ".lock"), timeout=30):
        folder.mkdir(parents=True, exist_ok=True)
        manifest_path = folder / "manifest.json"
        with (
            TemporaryDirectory(dir=folder, prefix=".work-") as scratch,
            duckdb.connect(
                config={"threads": 1, "memory_limit": "750MB", "temp_directory": scratch}
            ) as db,
        ):
            _load_inputs(db, reader, original, inputs["factors"], day)
            if manifest_path.is_file():
                record = json.loads(manifest_path.read_bytes())
                if (
                    record["inputs"] != inputs
                    or record["version"] != version
                    or record["trade_date"] != day
                ):
                    raise ValueError("derived_minute_version_conflict")
                readback = _readback(db, reader.file(record["files"][DERIVED]), version, expected)
                if readback != record["statistics"]:
                    raise ValueError("derived_minute_replay_mismatch")
            else:
                prices = immutable_parquet(db, _output_query(version), folder / "prices.parquet")
                readback = _readback(db, prices, version, expected)
                record = dict(
                    kind=DATASET,
                    trade_date=day,
                    adjustment=DERIVED,
                    price_source=DERIVED_LABEL,
                    version=version,
                    inputs=inputs,
                    files={DERIVED: file_reference(settings, prices)},
                    statistics=readback,
                    published_at=utc_now(),
                    assumption="同股当日共用一个正乘数，后复权价格按最接近的四位小数取整。",
                )
                json_new(manifest_path, record)
        ref = file_reference(settings, manifest_path)
        index_derived(settings, ref, record)
    return dict(day=day, manifest=ref, statistics=readback)
