"""Append verified vendor minutes to versioned formal partitions and advance the existing day index."""

from copy import deepcopy
import json
from pathlib import Path

import duckdb
import pandas as pd

from .infra.hashing import fingerprint
from .infra.artifacts import json_new, utc_now
from .infra.parquet import quote
from .infra.hashing import sha256
from .infra.publication import update_pointer, write_object
from .infra.artifacts import file_reference
from .minute_catalog import index_day, partitions
from .minute_job import START, END, job_folder
from .minute_opening import raw_stocks
from .minute_preferred import PREFERRED, SOURCE_COLUMNS, preferred_bars, quote_tables
from .minute_quality import immutable_parquet
from .minute_readback import verify_files
from .minute_source import KIND
from .infra.publication import PublicationReader


def unchanged(db, parent_file, new_file, new_codes):
    """Compare both sorted row streams in the database, including nulls and row counts."""
    q = "select * exclude(version) from read_parquet(?)"
    columns = db.execute("describe " + q, [str(parent_file)]).fetchall()
    new_columns = db.execute("describe " + q, [str(new_file)]).fetchall()
    appended = [c[0] for c in new_columns[len(columns):]]
    if columns != new_columns[:len(columns)] or (appended and tuple(appended) != SOURCE_COLUMNS):
        raise ValueError("published_schema_changed")
    if appended and db.execute("""select count(*) from read_parquet(?) where not stock_code=any(?::varchar[])
                  and (quote_source is distinct from 'PandaData' or num_trades_source is distinct from 'PandaData'
                       or num_trades_timing_diff is not null)""", [str(new_file), new_codes]).fetchone()[0]:
        raise ValueError("unrelated_minute_source_changed")
    same = " or ".join(f'p."{c[0]}" is distinct from n."{c[0]}"' for c in columns)
    different = db.execute(f"""with p as ({q}), n as ({q} where not stock_code=any(?::varchar[]))
                           select count(*) from p positional join n where {same}""",
                           [str(parent_file), str(new_file), new_codes]).fetchall()[0][0]
    if different:
        raise ValueError("previously_published_values_changed")


def make_revision(settings, reader, base, group, comparison, passing):
    day = group["day"]
    codes = sorted(r["stock_code"] for r in passing)
    if day != base["trade_date"] or len(codes) != len(set(codes)):
        raise ValueError("invalid_opening_publication_scope")
    proof = dict(
        parent=group["parent"],
        comparison=comparison,
        codes=codes,
        method="first_traded_minute",
        publisher_sha256=sha256(Path(__file__)),
    )
    preferred = sorted(r["stock_code"] for r in passing if r.get("quote_source") == "iFinD")
    if preferred:
        from . import minute_preferred
        proof.update(preferred_codes=preferred, ifind_quotes=group["receipts"]["high_frequency"],
                     field_rule=PREFERRED, field_rule_sha256=sha256(Path(minute_preferred.__file__)))
    inputs = base["inputs"] | {"opening_review": proof}
    version = fingerprint(inputs)
    folder = settings.core / KIND / day[:7] / day / version
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "manifest.json"
    if path.is_file():
        ref = file_reference(settings, path)
        result = reader.json(ref)
        if result["inputs"] != inputs or result["version"] != version:
            raise ValueError("conflicting_opening_release")
        for f in result["files"].values():
            reader.file(f)
        return ref, result
    sources = {k: reader.file(v) for k, v in base["files"].items()}
    stats = deepcopy(base["statistics"])
    ordinary = stats["plain"]
    n = len(codes)
    ordinary["rows"] += 240 * n
    for k in ("securities", "shares_verified", "cny_verified"):
        ordinary[k] += n
    ordinary["coverage"]["accepted"] += n
    ordinary["coverage"]["daily_price_difference"] -= n
    if ordinary["coverage"]["daily_price_difference"] == 0:
        del ordinary["coverage"]["daily_price_difference"]
    files = {}
    with duckdb.connect(config={"threads": 1, "memory_limit": "1050MB"}) as db:
        from_base = raw_stocks(db, reader, base, "plain", codes)
        quotes = quote_tables(reader, group) if preferred else {}
        frozen_rows = []
        changes = []
        for r in passing:
            code = r["stock_code"]
            ref, raw = from_base[code]
            if ref != r["raw"] or len(raw) != 240 or r["daily_trades"] != r["ifind_daily_trades"]:
                raise ValueError("ordinary_evidence_no_longer_matches")
            method = "first_traded_minute"
            first, leading = r["first_traded_at"], r["leading"]
            if code in preferred:
                raw = preferred_bars(day, r, raw, quotes[code])
                leading = int(raw.volume.gt(0).idxmax())
                first = raw.datetime.iloc[leading]
                method = PREFERRED
            elif preferred:
                raw = raw.assign(quote_source="PandaData", num_trades_source="PandaData", num_trades_timing_diff=None)
            frozen_rows.append(raw.assign(security_id=r["security_id"]))
            changes.append(
                dict(
                    stock_code=code,
                    security_id=r["security_id"],
                    first_trade=first, leading=leading, method=method,
                    day_count=r["daily_trades"],
                    amount_basis=r["amount_basis"],
                )
            )
        db.register("original_bars", pd.concat(frozen_rows, ignore_index=True))
        db.register("changes", pd.DataFrame(changes))
        old = {k: f"read_parquet({quote(p)})" for k, p in sources.items()}
        v = quote(version)
        added_sources = ", quote_source, num_trades_source, num_trades_timing_diff::boolean as num_trades_timing_diff" if preferred else ""
        prior_sources = (", 'PandaData' as quote_source, 'PandaData' as num_trades_source, "
                         "null::boolean as num_trades_timing_diff") if preferred else ""
        db.execute(
            f"""create temp table added as select security_id,symbol as stock_code,
                 cast(datetime as timestamp)::date as trade_date,cast(datetime as timestamp) as bar_time,
                 'plain' as adjustment,'1m' as frequency,{v} as version,open,high,low,close,
                 volume as volume_native,amount as amount_native,cast(num_trades as bigint) as num_trades,
                 volume as volume_shares,amount as amount_cny {added_sources} from original_bars"""
        ).fetchall()
        eligible = db.execute(
            f"""select count(*),countif(status='daily_price_difference' and shares_verified and cny_verified),
                  count(distinct c.security_id) from {old['coverage']} q join changes c using(stock_code,security_id)
                  where adjustment='plain'"""
        ).fetchall()[0]
        if (
            eligible != (n, n, n)
            or db.execute(f"select count(*) from {old['plain']} join changes using(stock_code)").fetchall()[
                0
            ][0]
        ):
            raise ValueError("target_keys_are_not_original_price_exceptions")
        statements = {
            "plain": f"""select * replace({v} as version) {prior_sources} from {old['plain']} union all by name
                         select * from added order by security_id,bar_time""",
            "post": f"select * replace({v} as version) from {old['post']}",
            "coverage": f"""select q.* replace({v} as version,case when c.stock_code is null then q.status
                          else 'accepted' end as status),
                       c.method as opening_check,
                       cast(c.first_trade as timestamp) as first_traded_at, c.leading as leading_empty_minutes,
                       cast(c.day_count as bigint) as ifind_daily_trades, c.amount_basis as ifind_amount_basis
                       from {old['coverage']} q left join changes c
                         on q.adjustment='plain' and q.stock_code=c.stock_code and q.security_id=c.security_id
                       order by q.stock_code,q.adjustment""",
        }
        for k, statement in statements.items():
            dst = immutable_parquet(db, statement, folder / (k + ".parquet"))
            files[k] = file_reference(settings, dst)
        result = dict(
            version=version,
            trade_date=day,
            inputs=inputs,
            files=files,
            statistics=stats,
            published_at=utc_now(),
        )
        new = {k: reader.file(f) for k, f in files.items()}
        # Read each finished file before exposing it to queries.
        unchanged(db, sources["plain"], new["plain"], codes)
        unchanged(db, sources["post"], new["post"], [])
        diff = db.execute(
            """with saved as (select * from read_parquet(?) where stock_code=any(?)),
                delta as ((from added except all from saved) union all (from saved except all from added))
                select count(*) from delta""",
            [str(new["plain"]), codes],
        ).fetchall()[0][0]
        if diff:
            raise ValueError("new_formal_rows_differ_from_vendor_minutes")
        newcov = f"read_parquet({quote(new['coverage'])})"
        restored = f"""select * exclude(opening_check,first_traded_at,leading_empty_minutes,ifind_daily_trades,ifind_amount_basis)
                     replace({quote(base['version'])} as version,case when opening_check is not null
                         then 'daily_price_difference' else status end as status) from {newcov}"""
        lost = db.execute(
            f"""with restored as ({restored}), prior as (select * from {old['coverage']}),
                    diff as ((from restored except all from prior) union all (from prior except all from restored))
                    select count(*) from diff"""
        ).fetchall()[0][0]
        flags = db.execute(
            f"""select stock_code from {newcov} where adjustment='plain' and status='accepted'
                      and opening_check is not null order by stock_code"""
        ).fetchall()
        if lost or [code for code, in flags] != codes:
            raise ValueError("formal_coverage_cannot_reproduce_original")
        verify_files(db, reader, result)
    json_new(path, result)
    return file_reference(settings, path), result


def publish(settings, comparison):
    reader = PublicationReader(settings)
    verified = reader.json(comparison)
    folder = settings.reports / KIND / "opening_review" / "ifind"
    job = job_folder(settings, START, END, 512)
    done = {}
    for g in verified["days"]:
        day = g["day"]
        passing = [r for r in g["records"] if not r["reasons"]]
        if not passing:
            continue
        (active,) = partitions(settings, day, day)
        parent = g["parent"]
        base = reader.json(parent)
        ref, result = make_revision(settings, reader, base, g, comparison, passing)
        cp = job / "days" / (day + ".json")
        record = json.loads(cp.read_bytes())
        if active["ref"] not in (parent, ref) or record["publication"] not in (parent, ref):
            raise ValueError("opening_day_changed_since_audit:" + day)
        if record["quality_sha256"] != base["inputs"]["quality_sha256"]:
            raise ValueError("original_minute_quality_version_changed")
        if record["publication"] == parent:
            prior_cp = write_object(settings, folder / "original_checkpoints", record)
        else:
            prior_cp = record["opening_review_prior_checkpoint"]
        index_day(settings, ref, result, expected_ref=parent)
        if record["publication"] != ref:
            latest = json.loads(cp.read_bytes())
            if latest != record:
                raise ValueError("opening_checkpoint_changed_during_publication")
            update_pointer(cp, record | dict(publication=ref, opening_review_prior_checkpoint=prior_cp))
        done[day] = ref
        if len(done) % 10 == 0:
            print("indexed", len(done), flush=True)
    result = write_object(
        settings,
        folder / "publications",
        dict(comparison=comparison, partitions=done, statistics=verified["statistics"]),
    )
    update_pointer(folder / "current.json", result)
    return result
