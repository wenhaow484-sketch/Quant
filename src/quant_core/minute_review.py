"""Catalog scoped timeout audits and the vendor bars retained with their daily reconciliation status."""

from .config import within_root
from .infra.parquet import quote
from .minute_catalog import connect
from .minute_source import METHODS, parameters
from .infra.publication import PublicationReader


def index_review(settings, report_ref):
    reader = PublicationReader(settings)
    report = reader.json(report_ref)
    with connect(settings, read_only=False) as db:
        db.execute("begin transaction")
        db.execute(
            """create table if not exists minute_timeout_audits(
            trade_date date, adjustment varchar, incident varchar, source_sha256 varchar,
            report_path varchar, report_sha256 varchar, primary key(trade_date,adjustment,incident))"""
        )
        db.execute(
            """create table if not exists minute_rechecked_sources(
            trade_date date, adjustment varchar, stock_code varchar, security_id varchar, quality_status varchar,
            source_sha256 varchar, receipt_sha256 varchar, data_path varchar, data_sha256 varchar,
            primary key(trade_date,adjustment,stock_code))"""
        )
        for g in report["groups"]:
            day, adj, source = g["day"], g["adjustment"], report["partitions"][g["day"]]
            current = db.execute(
                "select manifest_path,manifest_sha256 from minute_partitions where trade_date=?", [day]
            ).fetchone()
            if current != (source["path"], source["sha256"]):
                raise ValueError("minute_timeout_audit_source_changed")
            db.execute(
                "insert or replace into minute_timeout_audits values (?,?,?,?,?,?)",
                [
                    day,
                    adj,
                    report["settlement"]["sha256"],
                    source["sha256"],
                    report_ref["path"],
                    report_ref["sha256"],
                ],
            )
            for code, review in g["reviews"].items():
                receipt = reader.json(review["receipt"])
                if receipt["method"] != METHODS[adj] or receipt["params"] != parameters(
                    METHODS[adj], [code], day
                ):
                    raise ValueError("expected_independent_single_symbol_receipt")
                data = receipt["data"]
                reader.file(data)
                db.execute(
                    "insert or replace into minute_rechecked_sources values (?,?,?,?,?,?,?,?,?)",
                    [
                        day,
                        adj,
                        code,
                        review["security_id"],
                        review["quality_status"],
                        source["sha256"],
                        review["receipt"]["sha256"],
                        data["path"],
                        data["sha256"],
                    ],
                )
        _ancestry_table(db)
        _refresh_review_view(settings, db)
        db.commit()


def _ancestry_table(db):
    db.execute("""create table if not exists minute_opening_parents(
        trade_date date, current_sha256 varchar, parent_sha256 varchar, primary key(trade_date,current_sha256))""")


def record_parent(settings, db, day, current, parent):
    _ancestry_table(db)
    db.execute("insert or replace into minute_opening_parents values(?,?,?)",
               [day, current["sha256"], parent["sha256"]])
    if db.execute("select count(*) from duckdb_tables() where table_name='minute_rechecked_sources'").fetchall()[0][0]:
        _refresh_review_view(settings, db)


def _refresh_review_view(settings, db):
    paths = db.execute("select distinct data_path from minute_rechecked_sources order by data_path").fetchall()
    if paths:
        sources = " union all by name ".join(
            f"select *,{quote(p)} as review_path from read_parquet({quote(within_root(settings.warehouse,p).as_posix())},hive_partitioning=false)"
            for p, in paths
        )
        db.execute(
                f"""create or replace view minute_rechecked_bars as
                select f.security_id,f.stock_code,f.trade_date,cast(r.datetime as timestamp) as bar_time,
                    '1m' as frequency,f.adjustment,f.quality_status,'供应商单股复查' as price_source,
                    r.open,r.high,r.low,r.close,r.volume as volume_native,r.amount as amount_native,
                    cast(r.num_trades as bigint) as num_trades,r.num_trades>0 as has_trades,f.receipt_sha256
                from ({sources}) r join minute_rechecked_sources f on f.data_path=r.review_path
                    and f.stock_code=r.symbol and strftime(f.trade_date,'%Y%m%d')=r.date
                join minute_partitions p on p.trade_date=f.trade_date
                left join minute_opening_parents a on a.trade_date=p.trade_date and a.current_sha256=p.manifest_sha256
                where f.source_sha256=p.manifest_sha256 or f.source_sha256=a.parent_sha256"""
        )


def timeout_groups(settings, reader, selected, adjustment):
    evidence = reader.json(selected["ref"]).get("inputs", {}).get("opening_review", {}).get("parent", selected["ref"])
    with connect(settings, read_only=True) as db:
        if not db.execute(
            "select count(*) from duckdb_tables() where table_name='minute_timeout_audits'"
        ).fetchone()[0]:
            return []
        rows = db.execute(
            """select a.report_path,a.report_sha256 from minute_timeout_audits a
            join minute_partitions p using(trade_date) where a.trade_date=? and a.adjustment=?
            and a.source_sha256=? and p.manifest_sha256=? order by a.incident""",
            [selected["day"], adjustment, evidence["sha256"], selected["ref"]["sha256"]],
        ).fetchall()
    output = []
    for path, digest in rows:
        report = reader.json({"path": path, "sha256": digest})
        if report["partitions"][selected["day"]] != evidence:
            raise ValueError("minute_audit_partition_mismatch")
        output.extend(
            g for g in report["groups"] if (g["day"], g["adjustment"]) == (selected["day"], adjustment)
        )
    return output


def reviewed_rows(settings, reader, day, adjustment, code, review):
    receipt = reader.json(review["receipt"])
    reader.file(receipt["data"])
    with connect(settings, read_only=True) as db:
        return db.execute(
            """select bar_time,open,high,low,close,volume_native,amount_native,num_trades,has_trades
            from minute_rechecked_bars where trade_date=? and adjustment=? and stock_code=? and receipt_sha256=?
            order by bar_time""",
            [day, adjustment, code, review["receipt"]["sha256"]],
        ).df()
