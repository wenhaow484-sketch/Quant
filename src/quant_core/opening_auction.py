"""Published opening-auction observations, stored independently of the 240 minute bars."""

import json
import os
import time
from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
import pandas as pd

from .infra.hashing import fingerprint
from .config import within_root
from .infra.parquet import quote
from .infra.hashing import sha256
from .locking import connect_duckdb_with_retry, exclusive_catalog_lock
from .infra.publication import write_object
from .infra.artifacts import file_reference
from .infra.publication import PublicationReader


KIND = "stock_opening_auction_v1"
VOLUME = "ths_open_call_auction_vol_stock"
AMOUNT = "ths_open_call_auction_amt_stock"
FIELDS = (VOLUME, AMOUNT)
CENT = Decimal("0.01")
SCHEMA = {
    "trade_date": "DATE", "security_id": "VARCHAR", "stock_code": "VARCHAR",
    "auction_price": "DECIMAL(18,4)", "auction_volume_shares": "BIGINT",
    "auction_amount_cny": "DECIMAL(24,2)", "price_basis": "VARCHAR", "status": "VARCHAR",
    "source": "VARCHAR", "received_at": "TIMESTAMPTZ", "provider_available_at": "TIMESTAMPTZ",
    "raw_sha256": "VARCHAR", "version": "VARCHAR",
}


def request_body(day, codes):
    if not codes or len(set(codes)) != len(codes):
        raise ValueError("invalid_auction_request_members")
    return {"codes": ",".join(codes), "indipara": [
        {"indicator": field, "indiparams": [day]} for field in FIELDS
    ]}


def raw_pointer(settings, day, body):
    return settings.raw / "ifind" / KIND / day / (fingerprint(body) + ".json")


def unpack(result, codes):
    if result.get("errorcode") != 0:
        raise ValueError("unsuccessful_ifind_auction_receipt")
    tables = result.get("tables")
    if not isinstance(tables, list):
        raise ValueError("invalid_auction_response")
    expected = set(codes)
    rows = {}
    for item in tables:
        code = item["thscode"]
        if code not in expected or code in rows:
            raise ValueError("unexpected_auction_security")
        values = item["table"]
        if not all(isinstance(values.get(k), list) and len(values[k]) == 1 for k in FIELDS):
            raise ValueError("invalid_auction_fields")
        rows[code] = tuple(values[k][0] for k in FIELDS)
    return rows


def number(value):
    if value is None or pd.isna(value):
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


def observation(row, values):
    if values is None:
        return None, None, None, None, "missing_security"
    v, a = map(number, values)
    if v is None or a is None:
        return None, None, None, None, "missing_value"
    if (v < 0 or v != v.to_integral_value() or v >= 2**63 or a < 0 or a >= 10**22
            or a != a.quantize(CENT) or (v == 0) != (a == 0)):
        return None, None, None, None, "invalid_pair"
    if row.identity_warning:
        return None, int(v), a, None, "identity_unverified"
    if v == 0:
        return None, 0, a, None, "no_trade"
    daily_shares, daily_amount = number(row.volume_shares), number(row.amount_cny)
    if (row.is_suspended or (daily_shares is not None and v > daily_shares)
            or (daily_amount is not None and a > daily_amount + 1)):
        return None, int(v), a, None, "daily_turnover_conflict"
    opening = number(row.open)
    if opening is not None and opening > 0:
        if opening == opening.quantize(CENT) and abs(a - v * opening) < 1:
            return opening, int(v), a, "daily_open_checked_with_ifind", "traded"
        return None, int(v), a, None, "daily_price_conflict"
    implied = (a / v).quantize(CENT, rounding=ROUND_HALF_UP)
    if implied > 0 and implied * v == a:
        return implied, int(v), a, "ifind_amount_over_volume", "traded"
    return None, int(v), a, None, "price_unverified"


def dataset_rows(reader, day, universe, receipts, version):
    from .auction_preview import preview_observation, selected_preview_rows

    by_code = {}
    previews = {}
    daily = {row.stock_code: row for row in universe.itertuples(index=False)}
    for ref in receipts:
        raw = reader.json(ref)
        if raw.get("endpoint") == "stock_mcp_auction_preview_day":
            for code, shown, digest, received in selected_preview_rows(reader, raw, day, daily):
                if code in by_code:
                    raise ValueError("overlapping_auction_batches")
                previews[code] = shown
                by_code[code] = (None, digest, received)
            continue
        if raw.get("endpoint") == "stock_mcp_auction_day":
            if raw.get("day") != day or raw.get("indicators") != list(FIELDS):
                raise ValueError("wrong_mcp_auction_day")
            catalog_rows = reader.json(raw["sources"])
            if catalog_rows.get("provider") != "ifind_stock_mcp":
                raise ValueError("wrong_mcp_source_catalog")
            for code, volume, amount, source_id in raw["rows"]:
                if code in by_code:
                    raise ValueError("overlapping_auction_batches")
                source = catalog_rows["files"][str(source_id)]
                if not source["ref"]["path"].startswith(("raw/ifind_mcp/","raw/ifind_mcp_csv/")):
                    raise ValueError("wrong_mcp_raw_location")
                by_code[code] = ((volume,amount),source["ref"]["sha256"],source["received_at"])
            continue
        codes = raw["query"]["codes"].split(",")
        if raw["endpoint"] != "basic_data_service" or raw["query"] != request_body(day, codes):
            raise ValueError("wrong_opening_auction_request")
        values = unpack(raw["result"], codes)
        for code in codes:
            if code in by_code:
                raise ValueError("overlapping_auction_batches")
            by_code[code] = (values.get(code), ref["sha256"], raw["received_at"])
    if set(universe.stock_code) != set(by_code) or universe.stock_code.duplicated().any():
        raise ValueError("incomplete_auction_day_requests")
    result = []
    for row in universe.sort_values("stock_code").itertuples(index=False):
        values, digest, received = by_code[row.stock_code]
        if row.stock_code in previews:
            price, volume, amount, price_basis, status = preview_observation(row, *previews[row.stock_code])
            amount_basis = {"traded": "shares_times_unadjusted_open", "no_trade": "reported_zero"}.get(status)
        else:
            price, volume, amount, price_basis, status = observation(row, values)
            amount_basis = "provider_reported" if amount is not None else None
        security = None if row.identity_warning or pd.isna(row.security_id) else str(row.security_id)
        # Bind decimal strings at full precision. DuckDB samples Python Decimal columns to infer
        # their width and would otherwise reject larger values later in the same trading day.
        result.append((day, security, row.stock_code, str(price) if price is not None else None,
                       volume, str(amount) if amount is not None else None, price_basis,
                       status, "iFinD", received, None, digest, version, amount_basis))
    frame = pd.DataFrame(result, columns=[*SCHEMA, "amount_basis"], dtype=object)
    frame["auction_volume_shares"] = pd.array(frame["auction_volume_shares"], dtype="Int64")
    return frame


def catalog(settings, read_only=True):
    path = settings.state / (KIND + ".duckdb")
    return connect_duckdb_with_retry(path, read_only=read_only, timeout=5.0, interval=0.1)


def base_catalog(settings):
    """Access the independently reviewed partitions, including their still-empty keys."""
    db = catalog(settings)
    if not db.execute("select 1 from duckdb_views() where view_name='auction_base_daily'").fetchone():
        # Catalogs created before provisional quotes existed have just the original view.
        db.execute("create temp view auction_base_daily as select * from main.opening_auction_daily")
    return db


def screen_publication(db):
    if not db.execute("select 1 from duckdb_tables() where table_name='auction_screen_release'").fetchone():
        return None
    row = db.execute("select manifest_path,sha256,data_path from auction_screen_release").fetchone()
    return dict(path=row[0],sha256=row[1],data_path=row[2]) if row else None


def provisional_count(settings, first, last):
    with catalog(settings) as db:
        return db.execute("""select count(*) from opening_auction_daily where trade_date between ? and ?
                              and status='screen_provisional'""",[first,last]).fetchone()[0]


def with_screen_quotes(base, quotes, revision):
    """Use a matching screener quote only for its original unresolved stock, date and evidence."""
    return f"""select b.* replace(
           case when p.stock_code is not null then p.price else b.auction_price end as auction_price,
           coalesce(p.shares,b.auction_volume_shares) as auction_volume_shares,
           coalesce(p.cash,b.auction_amount_cny) as auction_amount_cny,
           case when p.stock_code is not null then case when p.shares>0 then 'unadjusted_daily_open' end else b.price_basis end as price_basis,
           case when p.stock_code is not null then 'screen_provisional' else b.status end as status,
           case when p.stock_code is not null then case when p.shares=0 then 'zero_from_reported_volume' else 'shares_times_unadjusted_open' end else b.amount_basis end as amount_basis),
           case when p.stock_code is not null then 'screen_unverified'
                when b.status in ('traded','no_trade') then 'verified' else 'unavailable' end as verification_status,
           case when p.stock_code is not null then {quote(revision)} end as screen_publication_sha256,
           p.original_status as screen_prior_status,p.amount_differs as screen_amount_differs
       from ({base} union all by name select null::varchar as source_channel,
             null::varchar as screen_raw_sha256,null::varchar as screen_volume_as_reported where false) b
       left join ({quotes}) p
          on b.trade_date=p.trade_date and b.stock_code=p.stock_code and b.security_id=p.security_id
          and b.auction_volume_shares is null and b.auction_amount_cny is null and b.status=p.original_status
          and b.source_channel='smart_stock_picking' and b.raw_sha256=p.screen_raw_sha256
          and b.screen_raw_sha256=p.screen_raw_sha256
          and try_cast(b.screen_volume_as_reported as decimal(30,8))=p.shares"""


def refresh_auction_views(settings, db):
    months = db.execute("select distinct strftime(trade_date,'%Y%m') from auction_partitions order by 1").fetchall()
    union = " union all by name ".join(f"select * from auctions_{m}" for m, in months)
    db.execute("create or replace view auction_base_daily as " + with_amount_basis(union))
    base = "select * from auction_base_daily"
    current = screen_publication(db)
    if current:
        data = quote(within_root(settings.warehouse,current["data_path"]).as_posix())
        quotes = f"""select p.* from read_parquet({data},hive_partitioning=false) p
                     join auction_screen_daily_basis d using(trade_date,daily_basis)"""
        public = with_screen_quotes(base,quotes,current["sha256"])
    else:
        public = base
    db.execute("create or replace view opening_auction_daily as " + public)


def releases(settings, start=None, end=None):
    if not (settings.state / (KIND + ".duckdb")).is_file():
        return {}
    with catalog(settings) as db:
        rows = db.execute("""select trade_date::varchar, version, manifest_path, manifest_sha256,
                                    expected, traded, no_trade, flagged
                             from auction_partitions where trade_date between ? and ?
                             order by trade_date desc""",[start or "0001-01-01",end or "9999-12-31"]).fetchall()
        current = screen_publication(db)
    screen = {"screen_ref":{"path":current["path"],"sha256":current["sha256"]}} if current else {}
    return {d: dict(version=v, ref=dict(path=p, sha256=h), expected=n, traded=t, no_trade=z, flagged=f,**screen)
            for d, v, p, h, n, t, z, f in rows}


def with_amount_basis(query):
    """Older partitions only contain direct provider amounts. Extend them at query time."""
    return f"""select * replace(coalesce(amount_basis, case when auction_amount_cny is not null
                then 'provider_reported' end) as amount_basis)
                from ({query} union all by name select null::varchar as amount_basis where false)"""


def publish_day(settings, day, source, universe, receipts):
    reader = PublicationReader(settings)
    has_preview = any(reader.json(ref).get("endpoint") == "stock_mcp_auction_preview_day" for ref in receipts)
    version = fingerprint(dict(day=day, source=source, receipts=receipts, contract=2 if has_preview else 1))
    frame = dataset_rows(reader, day, universe, receipts, version)
    schema = dict(SCHEMA, amount_basis="VARCHAR") if has_preview else SCHEMA
    ref, report = stage_partition(settings, day, source, receipts, version, frame, schema, set(universe.stock_code))
    register_partitions(settings, [(ref, report, None)])
    return report


def stage_partition(settings, day, source, receipts, version, frame, schema, members, **evidence):
    """Write and read back an immutable partition before selecting it in the live catalog."""
    if len(frame) != len(members) or set(frame.stock_code) != members:
        raise ValueError("auction_partition_roster_mismatch")
    counts = dict(Counter(frame.status))
    dest = settings.core / KIND / day / (version + ".parquet")
    dest.parent.mkdir(parents=True, exist_ok=True)
    fields = ",".join(f"cast({key} as {typ}) as {key}" for key, typ in schema.items())
    with TemporaryDirectory(dir=dest.parent) as scratch, duckdb.connect() as db:
        tmp = Path(scratch) / "auction.parquet"
        db.register("observations", frame)
        db.execute(f"copy (select {fields} from observations order by stock_code) to {quote(tmp)} (format parquet, compression zstd)")
        n, codes, bad = db.execute("""select count(*), count(distinct stock_code),
                           countif(trade_date!=? or version!=? or source!='iFinD' or
                               (status='traded' and (auction_price is null or auction_volume_shares<=0 or auction_amount_cny<=0)) or
                               (status='no_trade' and (auction_price is not null or auction_volume_shares!=0 or auction_amount_cny!=0)))
                           from read_parquet(?)""", [day, version, str(tmp)]).fetchone()
        if n != len(members) or codes != n or bad:
            raise ValueError("auction_partition_readback_failed")
        if dest.exists():
            if sha256(tmp) != sha256(dest):
                raise ValueError("different_preexisting_auction_partition")
        else:
            os.replace(tmp, dest)
    data = file_reference(settings, dest)
    report = dict(kind=KIND, trade_date=day, version=version, daily_source=source, raw=receipts,
                  data=data, expected=n, coverage=counts, **evidence)
    ref = write_object(settings, settings.reports / KIND / "manifests" / day, report)
    return ref, report


def register_partitions(settings, entries):
    """Select verified versions atomically and retain the manifest of every superseded partition."""
    with exclusive_catalog_lock(settings.state / (KIND + ".duckdb")), catalog(settings, False) as db:
        db.begin()
        db.execute("""create table if not exists auction_partitions(trade_date date primary key,
            version varchar, manifest_path varchar, manifest_sha256 varchar, data_path varchar,
            expected bigint, traded bigint, no_trade bigint, flagged bigint)""")
        changed = set()
        has_screen = screen_publication(db) is not None
        for ref, report, expected_previous in entries:
            day, version = report["trade_date"], report["version"]
            prior = db.execute("select version from auction_partitions where trade_date=?", [day]).fetchone()
            if prior and prior[0] == version:
                continue
            if (prior[0] if prior else None) != expected_previous:
                raise ValueError("existing_auction_release_has_other_inputs")
            if prior:
                db.execute("""create table if not exists auction_partition_history as
                              select * from auction_partitions where false""")
                db.execute("insert into auction_partition_history select * from auction_partitions where trade_date=?", [day])
                db.execute("delete from auction_partitions where trade_date=? and version=?", [day, expected_previous])
            counts, n = report["coverage"], report["expected"]
            traded, zero = counts.get("traded", 0), counts.get("no_trade", 0)
            db.execute("insert into auction_partitions values (?,?,?,?,?,?,?,?,?)",
                       [day, version, ref["path"], ref["sha256"], report["data"]["path"], n, traded, zero, n-traded-zero])
            if has_screen:
                source = PublicationReader(settings).json(ref)["daily_source"]
                db.execute("update auction_screen_daily_basis set daily_basis=? where trade_date=?",
                           [fingerprint(source),day])
            changed.add(date.fromisoformat(day).strftime("%Y%m"))
        for month in sorted(changed):
            paths = db.execute("""select data_path from auction_partitions where strftime(trade_date,'%Y%m')=?
                                  order by trade_date""", [month]).fetchall()
            files = ",".join(quote(within_root(settings.warehouse, p).as_posix()) for p, in paths)
            db.execute(f"create or replace view auctions_{month} as select * from read_parquet([{files}],hive_partitioning=false,union_by_name=true)")
        if changed:
            refresh_auction_views(settings,db)
        db.commit()


def read_auction(settings, ref, stock_code, limit=1, *, screen_ref=None):
    if not 1 <= limit <= 6000:
        raise ValueError("invalid_auction_read_limit")
    reader = PublicationReader(settings)
    manifest = reader.json(ref)
    if manifest["kind"] != KIND:
        raise ValueError("wrong_auction_manifest")
    data = str(reader.file(manifest["data"]))
    with duckdb.connect() as db:
        source_query = with_amount_basis("select * from read_parquet(?,hive_partitioning=false)")
        params = [data]
        if screen_ref:
            supplement=reader.json(screen_ref)
            day=manifest["trade_date"]
            basis=fingerprint(manifest["daily_source"])
            if supplement["daily_bases"].get(day)==basis and "publication_contract" in manifest:
                quotes="select * from read_parquet(?,hive_partitioning=false) where trade_date=? and daily_basis=?"
                source_query=with_screen_quotes(source_query,quotes,screen_ref["sha256"])
                params.extend([str(reader.file(supplement["data"])),day,basis])
            else:
                source_query=f"""select *,case when status in ('traded','no_trade') then 'verified'
                    else 'unavailable' end verification_status,null::varchar screen_publication_sha256,
                    null::varchar screen_prior_status,null::boolean screen_amount_differs from ({source_query})"""
        query = """select * replace (
                    strftime(received_at at time zone 'UTC','%Y-%m-%dT%H:%M:%S.%fZ') as received_at,
                    strftime(provider_available_at at time zone 'UTC','%Y-%m-%dT%H:%M:%S.%fZ') as provider_available_at)
                   from (""" + source_query + ") where version=?"
        params.append(manifest["version"])
        if stock_code:
            query += " and stock_code=?"
            params.append(stock_code)
        cursor = db.execute(query + " order by stock_code limit ?", [*params, limit])
        return [dict(zip([c[0] for c in cursor.description], row)) for row in cursor.fetchall()]
