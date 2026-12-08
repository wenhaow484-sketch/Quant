"""Immutable iFinD responses and local index publications."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import uuid
from pathlib import Path
from tempfile import NamedTemporaryFile

import duckdb
import pandas as pd

from .config import within_root
from .lake import sha256, utc_now
from .locking import connect_duckdb_with_retry, exclusive_catalog_lock

KIND = "ths_indices_v1"
QUOTE_FIELDS = ("pre_close", "open", "high", "low", "close", "volume", "amount")
QUOTE_COLUMNS = {"trade_date": "VARCHAR", "index_code": "VARCHAR",
                 **{k: "DOUBLE" for k in QUOTE_FIELDS}, "all_fields": "BOOLEAN"}
DIRECTORY_COLUMNS = {k: "VARCHAR" for k in (
    "trade_date", "index_code", "name", "group", "block_code", "start_date", "end_date", "scope")}
DIRECTORY_COLUMNS["priority"] = "INTEGER"


def catalogue_path(settings):
    return settings.state / f"{KIND}.duckdb"


def connect_catalog(settings, read_only=True):
    return connect_duckdb_with_retry(catalogue_path(settings), read_only=read_only)


def raw_path(settings, receipt_id):
    if not re.fullmatch("[0-9a-f]{64}", receipt_id):
        raise ValueError("invalid index receipt")
    return settings.raw / KIND / receipt_id[:2] / (receipt_id + ".json.gz")


def save_raw(settings, domain, params, payload, as_of):
    record = dict(domain=domain, as_of=as_of, retrieved_at=utc_now(), params=params, response=payload)
    content = json.dumps(record, ensure_ascii=False, allow_nan=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    receipt_id = hashlib.sha256(content).hexdigest()
    path = raw_path(settings, receipt_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp_path = Path(tmp.name)
        try:
            tmp.write(gzip.compress(content, compresslevel=2, mtime=0))
            tmp.flush()
            os.fsync(tmp.fileno())
        except BaseException:
            tmp.close()
            tmp_path.unlink(missing_ok=True)
            raise
    try:
        # Windows rename is atomic and refuses an existing destination. POSIX
        # rename can replace it, so use an atomic hard link there instead.
        if os.name == "nt":
            os.rename(tmp_path, path)
        else:
            os.link(tmp_path, path)
    except FileExistsError:
        if gzip.decompress(path.read_bytes()) != content:
            raise ValueError("index_raw_checksum_mismatch") from None
    finally:
        tmp_path.unlink(missing_ok=True)
    return receipt_id


def _decoded(settings, receipt_id):
    content = gzip.decompress(raw_path(settings, receipt_id).read_bytes())
    if hashlib.sha256(content).hexdigest() != receipt_id:
        raise ValueError("index_raw_checksum_mismatch")
    return json.loads(content)


def _init(db):
    db.execute("""CREATE TABLE IF NOT EXISTS partitions (
        domain VARCHAR, request_key VARCHAR, receipt_id VARCHAR, path VARCHAR, digest VARCHAR,
        row_count BIGINT, first_date VARCHAR, last_date VARCHAR, fetched_at VARCHAR,
        PRIMARY KEY(domain, request_key, receipt_id))""")


def save_partition(settings, domain, request_key, receipt_id, rows, columns):
    """Prepare a private Parquet, then register the immutable version in one short transaction."""
    if not re.fullmatch("[a-z_]+", domain) or not columns or not all(
            re.fullmatch("[a-z_][a-z_0-9]*", k) for k in columns):
        raise ValueError("invalid index schema")
    safe_types = {"VARCHAR", "DATE", "DOUBLE", "FLOAT", "BIGINT", "INTEGER", "BOOLEAN", "TIMESTAMP", "TIMESTAMPTZ"}
    if not set(columns.values()).issubset(safe_types):
        raise ValueError("invalid index column type")
    record = _decoded(settings, receipt_id)
    if any(not set(columns).issubset(row) for row in rows):
        raise ValueError("index_partition_columns_missing")
    folder = settings.core / KIND / domain / receipt_id[:2]
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (uuid.uuid4().hex + ".parquet")
    frame = pd.DataFrame.from_records(rows, columns=columns)
    projection = ", ".join(f'cast("{k}" as {typ}) as "{k}"' for k, typ in columns.items())
    with duckdb.connect() as db:
        db.register("incoming", frame)
        db.sql("select " + projection + " from incoming").write_parquet(str(path), compression="zstd")
        count = db.execute("select count(*) from read_parquet(?)", [str(path)]).fetchone()[0]
        if count != len(rows):
            raise ValueError("index_partition_readback_failed")
    days = [str(row["trade_date"])[:10] for row in rows if row.get("trade_date") is not None]
    as_of = str(record["as_of"])[:10]
    values = [domain, request_key, receipt_id, path.relative_to(settings.warehouse).as_posix(), sha256(path),
              count, min(days, default=as_of), max(days, default=as_of), record["retrieved_at"]]
    with exclusive_catalog_lock(catalogue_path(settings)), connect_catalog(settings, False) as db:
        _init(db)
        db.execute("insert into partitions values (?,?,?,?,?,?,?,?,?) on conflict do nothing", values)


_ACTIVE = """select * from partitions qualify row_number() over (
    partition by domain, request_key order by fetched_at desc, receipt_id desc)=1"""


def _refs(settings, domain=None, start=None, end=None):
    if not catalogue_path(settings).exists():
        return []
    clauses, args = ["true"], []
    for col, val in (("domain=?", domain), ("last_date>=?", start), ("first_date<=?", end)):
        if val is not None:
            clauses.append(col)
            args.append(val)
    with connect_catalog(settings) as db:
        result = db.execute("select * from (" + _ACTIVE + ") where " + " and ".join(clauses)
                            + " order by fetched_at desc, receipt_id desc", args)
        headers = [col[0] for col in result.description]
        return [dict(zip(headers, row)) for row in result.fetchall()]


def has_partition(settings, domain, request_key):
    if not catalogue_path(settings).exists():
        return False
    with connect_catalog(settings) as db:
        return db.execute("select exists(select 1 from partitions where domain=? and request_key=?)",
                          [domain, request_key]).fetchone()[0]


def partition_keys(settings, domain):
    return {r["request_key"] for r in _refs(settings, domain)}


def _paths(settings, refs):
    return [str(within_root(settings.warehouse, ref["path"])) for ref in refs]


def _row_dicts(cursor):
    keys = [v[0] for v in cursor.description]
    return [dict(zip(keys, row)) for row in cursor.fetchall()]


def published_directory(settings, day=None):
    refs = _refs(settings, "directory", end=day)
    if not refs:
        return []
    latest = max(refs, key=lambda r: (r["last_date"], r["fetched_at"]))
    with duckdb.connect() as db:
        return _row_dicts(db.execute(
            "select *, ? as directory_receipt_id from read_parquet(?) order by priority, index_code",
            [latest["receipt_id"], *_paths(settings, [latest])]))


def directory_history(settings):
    refs = _refs(settings, "directory")
    if not refs:
        return []
    with duckdb.connect() as db:
        return _row_dicts(db.execute("select * from read_parquet(?) order by trade_date desc, priority, index_code",
                                     [_paths(settings, refs)]))


def rows_for(settings, domain, day, index_code=None):
    refs = _refs(settings, domain, day, day)
    if not refs:
        return []
    args = [_paths(settings, refs), day]
    condition = ""
    if index_code:
        condition = " and index_code=?"
        args.append(index_code)
    with duckdb.connect() as db:
        return _row_dicts(db.execute("select * from read_parquet(?,union_by_name=true) where trade_date=?" +
                                    condition, args))


def _quote_query(settings, start, end, sql, args=()):
    refs = _refs(settings, "quotes", start, end)
    if not refs:
        return []
    # A narrower repair batch may overlap a published annual batch. Prefer the latest receipt.
    paths = _paths(settings, refs)
    versions = pd.DataFrame({"part_path": paths, "fetched_at": [r["fetched_at"] for r in refs],
                             "receipt_id": [r["receipt_id"] for r in refs]})
    amounts = _refs(settings, "quote_amounts", start, end)
    with duckdb.connect() as db:
        db.register("versions", versions)
        cte = """with hq as (
            select q.* exclude(filename), v.receipt_id from read_parquet(?,filename=true) q
            join versions v on replace(q.filename,chr(92),'/')=replace(v.part_path,chr(92),'/')
            where trade_date between ? and ?
            qualify row_number() over(partition by trade_date,index_code order by fetched_at desc, filename desc)=1)
            """
        params = [paths, start, end]
        if amounts:
            cte += """, extra as (
                select index_code,trade_date,amount,receipt_id from read_parquet(?)
                where trade_date between ? and ? and status='verified' and amount>=0
                qualify row_number() over(partition by trade_date,index_code order by observed_at desc, receipt_id desc)=1
            ), quotes as (
                select hq.* exclude(amount,all_fields),hq.amount as hq_amount,coalesce(hq.amount,extra.amount) as amount,
                    case when hq.amount is not null then 'history_data' when extra.amount is not null
                         then 'ths_trans_amt_index' end as amount_source,
                    case when hq.amount is not null then hq.receipt_id else extra.receipt_id end as amount_receipt_id,
                    (hq.all_fields or (extra.amount is not null and pre_close is not null and open is not null
                      and high is not null and low is not null and close is not null and volume is not null)) as all_fields
                from hq left join extra using (index_code,trade_date)) """
            params.extend([_paths(settings, amounts), start, end])
        else:
            cte += """, quotes as (select *, amount as hq_amount,
                       case when amount is not null then 'history_data' end as amount_source,
                       case when amount is not null then receipt_id end as amount_receipt_id from hq) """
        return _row_dicts(db.execute(cte + sql, [*params, *args]))


def quote_pairs(settings, start, end, complete_only=False):
    sql = "select index_code,trade_date from quotes" + (" where all_fields" if complete_only else "")
    return {(r["index_code"], str(r["trade_date"])) for r in _quote_query(settings, start, end, sql)}


def interval_counts(settings, start, end):
    counts = ", ".join(f'count_if("{key}" is null) as absent_{key}' for key in QUOTE_FIELDS)
    return _quote_query(settings, start, end, "select index_code,count(*) as observed,count_if(all_fields) as complete, "
                        + counts + " from quotes group by index_code")


def verified_price_pairs(settings, start, end):
    sql = """select index_code, trade_date from quotes
        where pre_close>0 and open>0 and close>0 and high>=greatest(open,close) and low<=least(open,close) and low>0"""
    return {(r["index_code"], r["trade_date"]) for r in _quote_query(settings, start, end, sql)}


def quote_coverage(settings):
    return _quote_query(settings, "0001-01-01", "9999-12-31", """
        select index_code,min(trade_date) first_date,max(trade_date) last_date,count(*) as "days",
               count(*) filter(where all_fields) complete_days
        from quotes group by index_code order by index_code""")


def read_quotes(settings, day, index_code=None):
    from .ths_index_job import lookback_sessions
    if not _refs(settings, "quotes", day, day):
        return []
    _, tenth, year_anchor = lookback_sessions(settings, day)
    wanted = [d for d in (day, tenth, year_anchor) if d]
    rows = _quote_query(settings, min(wanted), day, "select * from quotes where trade_date in "
                        "(select unnest(?))" + (" and index_code=?" if index_code else ""),
                        [wanted, index_code] if index_code else [wanted])
    by_key = {(r["index_code"], r["trade_date"]): r for r in rows}
    result = []
    for r in rows:
        if r["trade_date"] != day:
            continue
        def gain(base):
            return (r["close"] / base - 1) * 100 if base and base > 0 else None
        code = r["index_code"]
        result.append(r | {"pct_change": gain(r["pre_close"]),
                           "pct_10d": gain(by_key.get((code, tenth), {}).get("close")),
                           "pct_ytd": gain(by_key.get((code, year_anchor), {}).get("close"))})
    return sorted(result, key=lambda r: r["index_code"])


def status(settings):
    refs = _refs(settings)
    domains = {}
    for ref in refs:
        d = domains.setdefault(ref["domain"], {"partitions": 0, "rows": 0, "last_date": None})
        d["partitions"] += 1
        d["rows"] += ref["row_count"]
        if ref["row_count"]:
            d["last_date"] = max(d["last_date"] or "", ref["last_date"])
    current = published_directory(settings)
    return {"domains": domains, "directory_rows": len(current),
            "directory_scope": sorted({r["scope"] for r in current if r["scope"]}),
            "directory_snapshots": sorted(r["last_date"] for r in refs if r["domain"] == "directory"),
            "domain_row_counts": "physical_active_partitions",
            "universe_historical_completeness": "not_established"}


def validate(settings, domain=None):
    """Read back every active receipt/Parquet pair without issuing network requests."""
    refs = _refs(settings, domain)
    errors, validated_raw = [], set()
    with duckdb.connect() as db:
        for ref in refs:
            try:
                if ref["receipt_id"] not in validated_raw:
                    _decoded(settings, ref["receipt_id"])
                    validated_raw.add(ref["receipt_id"])
                path = _paths(settings, [ref])[0]
                rows = db.execute("select count(*) from read_parquet(?)", [path]).fetchone()[0]
                if sha256(Path(path)) != ref["digest"] or rows != ref["row_count"]:
                    errors.append(ref["request_key"])
            except (ValueError, OSError, duckdb.Error):
                errors.append(ref["request_key"])
    return {"verified_partitions": len(refs) - len(errors), "invalid": errors,
            "integrity": "failed" if errors else ("verified" if refs else "no_data")}
