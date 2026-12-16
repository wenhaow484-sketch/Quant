"""A small DuckDB index of accepted, immutable daily minute partitions."""

from __future__ import annotations

import json

import duckdb

from .config import within_root
from .infra.parquet import quote
from .locking import connect_duckdb_with_retry, exclusive_catalog_lock
from .minute_source import KIND
from .infra.publication import PublicationReader

TABLES = ("plain", "post", "coverage")
DERIVED = "post_derived"
DERIVED_LABEL = "推算后复权"


def location(settings):
    return settings.state / (KIND + ".duckdb")


def connect(settings, *, read_only):
    return connect_duckdb_with_retry(location(settings), read_only=read_only, timeout=6.0, interval=0.2)


def index_day(settings, ref, result, *, expected_ref=None):
    day = result["trade_date"]
    month = day[:7]
    with exclusive_catalog_lock(location(settings)), connect(settings, read_only=False) as db:
        db.execute("begin transaction")
        db.execute(
            """create table if not exists minute_partitions(trade_date date primary key,
            version varchar,manifest_path varchar,manifest_sha256 varchar,plain varchar,post varchar,
            coverage varchar,statistics json)"""
        )
        prior = db.execute(
            "select version,manifest_path,manifest_sha256 from minute_partitions where trade_date=?", [day]
        ).fetchall()
        if prior and prior[0][0] == result["version"]:
            if prior[0][1:] != (ref["path"], ref["sha256"]):
                raise ValueError("minute_catalog_version_reference_conflict")
            db.commit()
            return
        # None means the caller verified that no partition existed when planning.
        observed = prior[0][1:] if prior else None
        expected = (expected_ref["path"], expected_ref["sha256"]) if expected_ref is not None else None
        if observed != expected:
            raise ValueError("minute_source_revised_during_review")
        known_month = db.execute(
            "select exists(select 1 from minute_partitions where strftime(trade_date,'%Y-%m')=?)", [month]
        ).fetchall()[0][0]
        db.execute(
            "insert or replace into minute_partitions values(?,?,?,?,?,?,?,?)",
            [
                day,
                result["version"],
                ref["path"],
                ref["sha256"],
                *(result["files"][k]["path"] for k in TABLES),
                json.dumps(result["statistics"]),
            ],
        )
        parent = result.get("inputs", {}).get("opening_review", {}).get("parent")
        if parent:
            from .minute_review import record_parent
            record_parent(settings, db, day, ref, parent)
        refresh_month_views(settings, db, month, refresh_global=not known_month or bool(parent))
        db.commit()


def refresh_month_views(settings, db, month, *, refresh_global=False):
    """Refresh one month inside the caller's catalog transaction, including during index repair."""
    from datetime import date

    if date.fromisoformat(month + "-01").isoformat()[:7] != month:
        raise ValueError("invalid_minute_month")
    suffix = month.replace("-", "")
    months = []
    if refresh_global:
        months = [
            row[0]
            for row in db.execute(
                "select distinct strftime(trade_date,'%Y%m') as ym from minute_partitions order by ym"
            ).fetchall()
        ]
    for name in TABLES:
        paths = db.execute(
            f"select {name} from minute_partitions where strftime(trade_date,'%Y-%m')=? order by trade_date",
            [month],
        ).fetchall()
        selected = ",".join(quote(within_root(settings.warehouse, p[0]).as_posix()) for p in paths)
        db.execute(
            f"create or replace view minute_{name}_{suffix} as select * from read_parquet([{selected}],hive_partitioning=false,union_by_name=true)"
        )
        if months:
            # The global view references month views by name. A new day only changes its own month.
            union = " union all by name ".join(f"select * from minute_{name}_{ym}" for ym in months)
            db.execute(f"create or replace view minute_{name} as {union}")


def partitions(settings, start, end):
    if not location(settings).is_file():
        return []
    with connect(settings, read_only=True) as db:
        rows = db.execute(
            """select cast(trade_date as varchar),version,manifest_path,manifest_sha256,cast(statistics as varchar)
             from minute_partitions where trade_date between ? and ? order by trade_date desc""",
            [start, end],
        ).fetchall()
    return [
        dict(day=d, version=v, ref={"path": p, "sha256": h}, statistics=json.loads(s))
        for d, v, p, h, s in rows
    ]


def derived_partitions(settings, start, end):
    if not location(settings).is_file():
        return []
    with connect(settings, read_only=True) as db:
        if not db.execute(
            "select count(*) from duckdb_tables() where schema_name='main' and table_name='minute_post_derived_partitions'"
        ).fetchone()[0]:
            return []
        rows = db.execute(
            """select cast(d.trade_date as varchar),d.version,d.manifest_path,d.manifest_sha256
               from minute_post_derived_partitions d join minute_partitions p using(trade_date)
               where d.source_sha256=p.manifest_sha256 and d.source_path=p.manifest_path
               and d.trade_date between ? and ? order by d.trade_date desc""", [start, end]
        ).fetchall()
    return [dict(day=d, version=v, ref={"path": p, "sha256": h}) for d,v,p,h in rows]


def index_derived(settings, ref, manifest):
    """Register an independently verified derivative in a short catalog-only transaction."""
    source = manifest["inputs"]["source"]
    day = manifest["trade_date"]
    with exclusive_catalog_lock(location(settings)), connect(settings, read_only=False) as db:
        db.execute("begin transaction")
        active = db.execute("select manifest_path,manifest_sha256 from minute_partitions where trade_date=?",
                            [day]).fetchone()
        if active != (source["path"], source["sha256"]):
            raise ValueError("minute_derived_source_changed")
        db.execute("""create table if not exists minute_post_derived_partitions(
            trade_date date primary key,version varchar not null,manifest_path varchar not null,
            manifest_sha256 varchar not null,source_path varchar not null,source_sha256 varchar not null,
            price_path varchar not null)""")
        existing = db.execute("select version,manifest_path,manifest_sha256 from minute_post_derived_partitions where trade_date=?",
                              [day]).fetchone()
        if existing == (manifest["version"], ref["path"], ref["sha256"]):
            db.commit()
            return
        if existing and existing[0] == manifest["version"]:
            raise ValueError("minute_derived_reference_conflict")
        db.execute("insert or replace into minute_post_derived_partitions values(?,?,?,?,?,?,?)",
                   [day, manifest["version"], ref["path"], ref["sha256"], source["path"], source["sha256"],
                    manifest["files"][DERIVED]["path"]])
        paths = db.execute("select price_path from minute_post_derived_partitions order by trade_date").fetchall()
        files = ",".join(quote(within_root(settings.warehouse, path).as_posix()) for path, in paths)
        db.execute(f"""create or replace view minute_post_derived as
            select b.* from read_parquet([{files}],hive_partitioning=false) b
            join minute_post_derived_partitions d on b.trade_date=d.trade_date and b.version=d.version
            join minute_partitions p on p.trade_date=d.trade_date and p.manifest_sha256=d.source_sha256
                                    and p.manifest_path=d.source_path""")
        db.commit()


def read_rows(reader, ref, table, *, symbol=None, adjustment=None, limit=40):
    if table not in (*TABLES, DERIVED) or not 1 <= limit <= 10000 or adjustment not in (None, "plain", "post", DERIVED):
        raise ValueError("invalid_minute_query")
    path = str(reader.file(reader.json(ref)["files"][table]))
    clauses, params = [], [path]
    for column, value in (("stock_code", symbol), ("adjustment", adjustment)):
        if value:
            clauses.append(column + "=?")
            params.append(value)
    where = " where " + " and ".join(clauses) if clauses else ""
    order = "stock_code,adjustment" if table == "coverage" else "security_id,bar_time"
    with duckdb.connect() as db:
        cursor = db.execute(
            f"select * from read_parquet(?,hive_partitioning=false) {where} order by {order} limit ?",
            [*params, limit],
        )
        return [dict(zip((c[0] for c in cursor.description), row)) for row in cursor.fetchall()]


def bars(settings, day_from, day_to, adjustment, *, symbol=None, limit=40):
    if adjustment not in (*TABLES, DERIVED) or not 1 <= limit <= 10000:
        raise ValueError("invalid_minute_query")
    reader = PublicationReader(settings)
    rows: list[dict] = []
    catalog = derived_partitions if adjustment == DERIVED else partitions
    for p in reversed(catalog(settings, day_from, day_to)):
        rows.extend(read_rows(reader, p["ref"], adjustment, symbol=symbol, limit=limit - len(rows)))
        if len(rows) == limit:
            break
    return rows
