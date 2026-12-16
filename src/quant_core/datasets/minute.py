"""Published minute reads."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
import warnings

import pandas as pd

from ..config import Settings, load_settings
from ..infra.database import memory_database
from ..infra.publication import PublicationReader
from .query import coverage, security_code, check_limit, date_range
from .snapshots import resolve_domain


def _minute_partitions(settings: Settings | None, start: str, end: str, adjustment: str, snapshot=None):
    from .. import minute_catalog

    first, last = date.fromisoformat(start).isoformat(), date.fromisoformat(end).isoformat()
    if first > last:
        raise ValueError("day_from 不能晚于 day_to")
    if adjustment not in (*minute_catalog.TABLES, minute_catalog.DERIVED):
        raise ValueError("invalid_minute_query")
    resolved = settings or load_settings()
    frozen = resolve_domain(snapshot, "minute_bars")
    if frozen is not None:
        selected = frozen["post_derived" if adjustment == minute_catalog.DERIVED else "base"]
        return PublicationReader(resolved), [
            dict(day=day, **part) for day, part in sorted(selected.items()) if first <= day <= last
        ]
    catalog = (
        minute_catalog.derived_partitions
        if adjustment == minute_catalog.DERIVED
        else minute_catalog.partitions
    )
    return PublicationReader(resolved), list(reversed(catalog(resolved, first, last)))


def partition_manifest(reader, part):
    manifest = reader.json(part["ref"])
    if manifest["trade_date"] != part["day"] or manifest["version"] != part["version"]:
        raise ValueError("分钟文件与登记日期或版本不一致")
    return manifest


def _minute_batches(reader, partitions, adjustment: str, symbol: str | None, limit: int | None):
    where = " WHERE stock_code = ?" if symbol else ""
    order = "stock_code, adjustment" if adjustment == "coverage" else "security_id, bar_time"
    remaining = limit
    for part in partitions:
        ref = part["ref"]
        manifest = partition_manifest(reader, part)
        path = reader.file(manifest["files"][adjustment])
        params = [str(path), *([symbol] if symbol else [])]
        sql = f"SELECT * FROM read_parquet(?, hive_partitioning=false){where} ORDER BY {order}"
        with memory_database() as db:
            cursor = (
                db.execute(sql, params)
                if remaining is None
                else db.execute(sql + " LIMIT ?", [*params, remaining])
            )
            names = [column[0] for column in cursor.description]
            while rows := cursor.fetchmany(16_384):
                frame = pd.DataFrame.from_records(rows, columns=names)
                frame.attrs.update(
                    dataset="stock_minute_v1",
                    adjustment=adjustment,
                    trade_date=part["day"],
                    release_sha256=ref["sha256"],
                )
                yield frame
                if remaining is not None:
                    remaining -= len(frame)
                    if remaining == 0:
                        return


def _minute_count(reader, partitions, adjustment: str, symbol: str | None) -> int:
    total = 0
    with memory_database() as db:
        for part in partitions:
            manifest = partition_manifest(reader, part)
            stats = manifest.get("statistics", {})
            stats = stats if adjustment == "post_derived" else stats.get(adjustment, {})
            if not symbol and "rows" in stats:
                total += int(stats["rows"])
                continue
            path = str(reader.file(manifest["files"][adjustment]))
            sql = "SELECT count(*) FROM read_parquet(?, hive_partitioning=false)"
            count = (
                db.execute(sql + " WHERE stock_code = ?", [path, symbol])
                if symbol
                else db.execute(sql, [path])
            )
            (matched,) = count.fetchall()[0]
            total += matched
    return total


def iter_minute_batches(
    settings: Settings | None = None,
    *,
    day_from: str,
    day_to: str,
    adjustment: str = "plain",
    symbol: str | None = None,
    snapshot=None,
) -> Iterator[pd.DataFrame]:
    """固定本次选择的已发布日分区，按日期顺序读取，每批最多 16,384 行。"""
    reader, parts = _minute_partitions(settings, day_from, day_to, adjustment, snapshot)
    return _minute_batches(reader, parts, adjustment, security_code(symbol), None)


def read_minute(
    settings: Settings | None = None,
    *,
    day_from: str,
    day_to: str,
    adjustment: str = "plain",
    symbol: str | None = None,
    snapshot=None,
    limit: int | None = None,
    strict: bool = False,
) -> pd.DataFrame:
    """默认完整读回已发布的分钟分区。指定 limit 时标注返回和匹配的行数；大区间可用 iter_minute_batches。"""
    from .query import expected_days

    check_limit(limit)
    day_from, day_to = date_range(day_from, day_to)
    expected = expected_days(settings or load_settings(), day_from, day_to, snapshot) if strict else None
    reader, parts = _minute_partitions(settings, day_from, day_to, adjustment, snapshot)
    meta = coverage(day_from, day_to, [p["day"] for p in parts], expected=expected, strict=strict)
    code = security_code(symbol)
    chunks = list(_minute_batches(reader, parts, adjustment, code, limit))
    if chunks:
        frame = pd.concat(chunks, ignore_index=True)
    else:
        from ..schemas import SCHEMAS

        table = "minute_coverage" if adjustment == "coverage" else "minute_bars"
        frame = pd.DataFrame(columns=list(SCHEMAS[table].column_map))
    returned = len(frame)
    total = (
        _minute_count(reader, parts, adjustment, code)
        if limit is not None and returned == limit
        else returned
    )
    frame.attrs = dict(
        dataset="stock_minute_v1",
        adjustment=adjustment,
        release_sha256_by_day={p["day"]: p["ref"]["sha256"] for p in parts},
        total_rows=total,
        returned_rows=returned,
        truncated=returned < total,
        **meta,
    )
    if returned < total:
        warnings.warn(
            f"read_minute({day_from}..{day_to}) 已按 limit={limit} 截断：返回 {returned:,} / {total:,} 行",
            UserWarning,
            stacklevel=2,
        )
    return frame
