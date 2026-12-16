"""Published auction reads."""

from __future__ import annotations

from pathlib import Path
import warnings

import pandas as pd

from ..config import Settings, load_settings
from ..infra.database import memory_database
from ..infra.publication import PublicationReader
from .query import coverage, describe, security_code, check_limit, date_range
from .snapshots import resolve_domain


from ..schemas import SCHEMAS
from ..infra.parquet import quote


def _empty(schema):
    return "select " + ", ".join(f'null::{typ} as "{k}"' for k, typ in schema.items()) + " where false"


def auction_source(settings, selected):
    """Build the same 29-column query for 2020 partitions and new after-close releases."""
    from .. import opening_auction as auction
    from ..infra.hashing import fingerprint

    reader = PublicationReader(settings)
    schema = SCHEMAS["opening_auction_daily"].duckdb_types
    if not selected:
        return _empty(schema), []
    paths = []
    bases = {}
    screen_ref = next(iter(selected.values())).get("screen_ref")
    supplement = reader.json(screen_ref) if screen_ref else None
    for day, item in sorted(selected.items()):
        manifest = reader.json(item["ref"])
        if (
            manifest["kind"] != auction.KIND
            or manifest["trade_date"] != day
            or manifest["version"] != item["version"]
            or item.get("screen_ref") != screen_ref
            or int(manifest["expected"]) != int(item["expected"])
        ):
            raise ValueError("竞价日分区、版本或补充报价清单不匹配")
        paths.append(reader.file(manifest["data"]).as_posix())
        if supplement and "publication_contract" in manifest:
            basis = fingerprint(manifest["daily_source"])
            if supplement["daily_bases"].get(day) == basis:
                bases[day] = basis
    # Declare absent optional evidence with explicit SQL types, never inferred integer NULLs.
    core = dict(list(schema.items())[:-4])
    base = (
        _empty(core)
        + " union all by name select * from read_parquet(?,union_by_name=true,hive_partitioning=false)"
    )
    base = auction.with_amount_basis(base)
    params = [paths]
    if bases and supplement and screen_ref:
        matches = ",".join(f"({quote(day)}::DATE, {quote(basis)})" for day, basis in bases.items())
        quotes = (
            "select p.* from read_parquet(?,hive_partitioning=false) p join (values "
            + matches
            + ") d(trade_date,daily_basis) using(trade_date,daily_basis)"
        )
        params.append(reader.file(supplement["data"]).as_posix())
        sql = auction.with_screen_quotes(base, quotes, screen_ref["sha256"])
    else:
        sql = f"""select *,case when status in ('traded','no_trade') then 'verified'
                 else 'unavailable' end verification_status,null::varchar screen_publication_sha256,
                 null::varchar screen_prior_status,null::boolean screen_amount_differs from ({base})"""
    return sql, params


def _months(selected):
    if not selected:
        yield "", {}
    for month in sorted({d[:7] for d in selected}):
        yield month, {d: i for d, i in selected.items() if d.startswith(month)}


def _source(settings, month, subset, use_replica):
    if use_replica and len(subset) > 1:
        from .replicas import auction_replica

        path = auction_replica(settings, month, subset)
        if path:
            return "select * from read_parquet(?,hive_partitioning=false)", [str(path)], True
    source, args = auction_source(settings, subset)
    return source, args, False


def read_auction(
    settings: Settings | None = None,
    *,
    day_from: str,
    day_to: str,
    stock_code: str | None = None,
    verified_only: bool = True,
    limit: int | None = None,
    snapshot=None,
    strict: bool = False,
    use_replica: bool = True,
) -> pd.DataFrame:
    """Read only requested days. Provisional quotes never pass verified_only."""
    from .. import opening_auction as auction
    from .query import expected_days

    start, end = date_range(day_from, day_to)
    check_limit(limit, 500_000)
    code = security_code(stock_code)
    resolved = settings or load_settings()
    pins = resolve_domain(snapshot, "opening_auction")
    if pins is None:
        pins = auction.releases(resolved, start, end)
    selected = {d: i for d, i in pins.items() if start <= d <= end}
    expected = expected_days(resolved, start, end, snapshot) if strict else None
    meta = coverage(start, end, selected, expected=expected, strict=strict)
    # Read and order at most one month in DuckDB. A small limit never forces sorting all historical rows.
    frames, copied = [], []
    total, remaining = 0, limit
    with memory_database(memory_limit="1GB") as db:
        for month, subset in _months(selected):
            source, params, replicated = _source(resolved, month, subset, use_replica)
            if replicated:
                copied.append(month)
            where = "trade_date between ? and ?"
            params.extend([min(subset, default=start), max(subset, default=end)])
            if code:
                where += " and stock_code=?"
                params.append(code)
            if verified_only:
                where += " and verification_status='verified'"
            sql = f"from ({source}) where {where}"
            order = " order by trade_date, stock_code"
            if remaining is None:
                part = db.execute("select * " + sql + order, params).df()
                total += len(part)
            elif remaining == 0:
                total += db.execute("select count(*) " + sql, params).fetchone()[0]
                continue
            else:
                part = db.execute(
                    "select *,count(*) over() as _matched " + sql + order + " limit ?", [*params, remaining]
                ).df()
                counts = part.pop("_matched")
                total += int(counts.iloc[0]) if len(counts) else 0
                remaining -= len(part)
            frames.append(part)
    result = frames[0] if len(frames) == 1 else pd.concat(frames, ignore_index=True)
    if len(result) < total:
        warnings.warn(
            f"read_auction({start}..{end}) 已按 limit={limit} 截断，返回 {len(result):,} / {total:,} 行",
            UserWarning,
            stacklevel=2,
        )
    return describe(
        result,
        dataset=auction.KIND,
        verified_only=verified_only,
        total=total,
        release_sha256_by_day={d: v["ref"]["sha256"] for d, v in selected.items()},
        screen_sha256=next(
            (v["screen_ref"]["sha256"] for v in selected.values() if v.get("screen_ref")), None
        ),
        replica_months=copied,
        **meta,
    )


def read_pinned_auction_capacity(settings: Settings, manifests: dict[str, dict[str, str]]) -> pd.DataFrame:
    """Read only independently verified base observations from the selected daily releases."""

    reader = PublicationReader(settings)
    paths = []
    expected = {}
    for day, ref in sorted(manifests.items()):
        manifest = reader.json(ref)
        if manifest["trade_date"] != day or manifest["kind"] != "stock_opening_auction_v1":
            raise ValueError("竞价输入清单日期或类型不一致")
        path = reader.file(manifest["data"])
        expected[path] = (day, int(manifest["expected"]))
        paths.append(path.as_posix())
    if not paths:
        raise ValueError("缺少已固定的竞价日分区")
    with memory_database() as con:
        observed = con.execute(
            """
            SELECT filename, min(trade_date)::VARCHAR, max(trade_date)::VARCHAR, count(*), count(trade_date)
            FROM read_parquet(?, filename=true, union_by_name=true, hive_partitioning=false)
            GROUP BY filename
        """,
            [paths],
        ).fetchall()
        if len(observed) != len(expected) or any(
            low != high or n != dated or expected.get(Path(name).resolve()) != (low, n)
            for name, low, high, n, dated in observed
        ):
            raise ValueError("竞价物理分区的日期或行数与冻结清单不一致")
        return con.execute(
            """
            SELECT trade_date::VARCHAR AS trade_date, security_id,
                   CASE WHEN status='no_trade' THEN 0.0 ELSE auction_amount_cny END AS auction_amount_cny,
                   TRUE AS auction_verified
            FROM read_parquet(?, union_by_name=true, hive_partitioning=false)
            WHERE status IN ('traded','no_trade')
        """,
            [paths],
        ).df()
