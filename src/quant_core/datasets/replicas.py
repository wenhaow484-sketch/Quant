"""Optional derived copies. A matching source selection is required on every read."""

from __future__ import annotations

import json
import os
from uuid import uuid4

from ..infra.artifacts import file_reference
from ..infra.database import memory_database
from ..infra.hashing import fingerprint
from ..infra.locking import exclusive_file_lock
from ..infra.parquet import quote
from ..infra.publication import PublicationReader, update_pointer, write_object

KIND = "query_replica_v1"
INDEX_TABLES = ("quotes", "breadth", "index_members", "block_members")


def _pointer(settings, table, period):
    return settings.reports / KIND / table / (period + ".json")


def _load(settings, table, period, inputs, *, partial=False):
    try:
        reader = PublicationReader(settings)
        pointer = _pointer(settings, table, period)
        if not pointer.is_file():
            return None
        receipt = reader.json(json.loads(pointer.read_bytes()))
        if (receipt["kind"], receipt["table"], receipt["period"], receipt["verified"]) != (
            KIND,
            table,
            period,
            True,
        ):
            return None
        if partial:
            if any(receipt["inputs"].get(k) != v for k, v in inputs.items()):
                return None
            if any(min(inputs) <= k <= max(inputs) and k not in inputs for k in receipt["inputs"]):
                return None
        elif receipt["inputs"] != inputs:
            return None
        return reader.file(receipt["data"])
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        # No cached rows may survive a failed integrity check. Original pins remain mandatory.
        return None


def _auction_inputs(selected):
    return {day: fingerprint(part) for day, part in selected.items()}


def auction_replica(settings, month, subset):
    return _load(settings, "opening_auction", month, _auction_inputs(subset), partial=True)


def index_inputs(refs, domain, start, end):
    names = {domain, "quote_amounts"} if domain == "quotes" else {domain}
    return [
        ref
        for ref in refs
        if ref["domain"] in names and ref["first_date"] <= end and ref["last_date"] >= start
    ]


def index_replica(settings, domain, year, refs):
    return _load(settings, domain, str(year), fingerprint(refs))


def _publish(settings, table, period, inputs, source, expected=None):
    """Compare the complete multiset including duplicates, nulls, column order and SQL types."""
    pointer = _pointer(settings, table, period)
    with exclusive_file_lock(pointer.with_suffix(".lock"), timeout=30):
        previous = _load(settings, table, period, inputs)
        if previous:
            return dict(table=table, period=period, state="reused")
        folder = settings.mart / KIND / table
        folder.mkdir(exist_ok=True, parents=True)
        path = folder / (period + "-" + uuid4().hex + ".parquet")
        temp = path.with_suffix(".partial")
        try:
            with memory_database(memory_limit="1536MB") as db:
                sql, params = source(db)
                db.execute("create temp table original as " + sql, params)
                rows = db.execute("select count(*) from original").fetchone()[0]
                if not rows or expected is not None and rows != expected:
                    raise ValueError(f"查询副本原始行数异常 {table} {period}")
                key = "stock_code" if table == "opening_auction" else "index_code"
                db.execute(
                    f"COPY (select * from original order by trade_date,{key}) TO {quote(temp.as_posix())} "
                    "(FORMAT PARQUET,COMPRESSION ZSTD,ROW_GROUP_SIZE 16384)"
                )
                db.execute(
                    "create temp view replica as select * from read_parquet("
                    + quote(temp.as_posix())
                    + ",hive_partitioning=false)"
                )

                def types(relation):
                    return [row[:2] for row in db.execute("describe " + relation).fetchall()]

                if types("original") != types("replica"):
                    raise ValueError("副本字段或类型不一致")
                for a, b in [("original", "replica"), ("replica", "original")]:
                    if db.execute(f"(from {a} except all from {b}) limit 1").fetchone():
                        raise ValueError(f"查询副本逐行比对失败 {table} {period}")
            os.rename(temp, path)
            receipt = dict(
                kind=KIND,
                table=table,
                period=period,
                inputs=inputs,
                rows=rows,
                verified=True,
                data=file_reference(settings, path),
            )
            ref = write_object(settings, pointer.parent / "receipts", receipt)
            update_pointer(pointer, ref)
            if _load(settings, table, period, inputs) != path:
                raise ValueError("副本重新打开校验失败")
            return dict(table=table, period=period, state="verified", rows=rows, bytes=path.stat().st_size)
        finally:
            temp.unlink(missing_ok=True)


def build(settings, *, domain="all", period=None, progress=None):
    """Rebuild each complete selected month/year independently. No changes to original catalogs."""
    from .. import opening_auction, ths_index_store
    from .auction import auction_source
    from .index_source import index_source

    if domain not in {"all", "opening_auction", "ths_indices"}:
        raise ValueError("未知查询副本")
    done = []

    def report(entry):
        done.append(entry)
        if progress:
            progress(entry)

    if domain in {"all", "opening_auction"}:
        selected = opening_auction.releases(settings)
        for month in sorted({d[:7] for d in selected}):
            if period and not month.startswith(period):
                continue
            parts = {d: item for d, item in selected.items() if d.startswith(month)}
            report(
                _publish(
                    settings,
                    "opening_auction",
                    month,
                    _auction_inputs(parts),
                    lambda db, parts=parts: auction_source(settings, parts),
                    expected=sum(v["expected"] for v in parts.values()),
                )
            )
    if domain in {"all", "ths_indices"}:
        refs = ths_index_store._refs(settings)
        for table in INDEX_TABLES:
            years = {
                str(y)
                for r in refs
                if r["domain"] == table
                for y in range(int(r["first_date"][:4]), int(r["last_date"][:4]) + 1)
            }
            for year in sorted(years):
                if period and period[:4] != year:
                    continue
                start, end = year + "-01-01", year + "-12-31"
                items = index_inputs(refs, table, start, end)
                report(
                    _publish(
                        settings,
                        table,
                        year,
                        fingerprint(items),
                        lambda db: index_source(db, settings, items, table, start, end),
                    )
                )
    if not done:
        raise ValueError("无匹配的已发布分区")
    return done
