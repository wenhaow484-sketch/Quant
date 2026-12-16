"""龙虎榜读取以月清单为准。绝对路径视图仅供旧版外部查询兼容。"""

from __future__ import annotations

from datetime import date
import re
import pandas as pd

from ..infra.database import catalog_connection, memory_database
from ..infra.publication import PublicationReader
from ..schemas import SCHEMAS
from .query import coverage, describe, security_code

KIND = "stock_lhb_v1"


def manifest_refs(settings, start=None, end=None):
    path = settings.state / (KIND + ".duckdb")
    if not path.is_file():
        return {}
    with catalog_connection(path) as db:
        rows = db.execute(
            """SELECT month,manifest_path,manifest_sha256 FROM lhb_months
            WHERE month BETWEEN ? AND ? ORDER BY month""",
            [(start or "0001-01")[:7], (end or "9999-12")[:7]],
        ).fetchall()
    return {m: dict(path=p, sha256=s) for m, p, s in rows}


def monthly(settings, refs):
    reader = PublicationReader(settings)
    result = {}
    for month, ref in sorted(refs.items()):
        manifest = reader.json(ref)
        if (
            manifest["month"] != month
            or not manifest["days"]
            or any(date.fromisoformat(day).isoformat()[:7] != month for day in manifest["days"])
        ):
            raise ValueError("lhb_month_key_mismatch")
        result[month] = manifest
    return result


def query(settings, *, day=None, symbol=None, first=None, last=None, refs=None):
    if day is not None:
        target = date.fromisoformat(day).isoformat()
        if (first and first > target) or (last and last < target):
            raise ValueError("指定交易日不在请求范围")
        first = last = target
    if first is not None:
        first = date.fromisoformat(first).isoformat()
    if last is not None:
        last = date.fromisoformat(last).isoformat()
    if first and last and first > last:
        raise ValueError("invalid_lhb_query_range")
    symbol = security_code(symbol)
    if symbol is not None and not re.fullmatch(r"[0-9]{6}(?:\.(?:SH|SZ))?", symbol):
        raise ValueError("invalid_lhb_query_code")
    if not (day or symbol or (first and last)):
        raise ValueError("select_lhb_day_or_security")
    if refs is None:
        refs = manifest_refs(settings, first, last)
    refs = {
        m: ref for m, ref in refs.items() if (not first or first[:7] <= m) and (not last or m <= last[:7])
    }
    months = monthly(settings, refs)
    days = sorted(
        d
        for body in months.values()
        for d in body["days"]
        if (not first or first <= d) and (not last or last >= d)
    )
    versions = [
        dict(month=m, version=body["version"], manifest_sha256=refs[m]["sha256"])
        for m, body in months.items()
    ]
    result = dict(
        events=[],
        seats=[],
        coverage=[],
        versions=versions,
        **coverage(first, last, days, expected=[day] if day else None),
    )
    if not days:
        return result
    reader = PublicationReader(settings)
    with memory_database() as db:
        for table, order in (
            ("events", "stock_code,type,source_row"),
            ("seats", "stock_code,type,side,rank,source_row"),
            ("coverage", "method"),
        ):
            paths = [str(reader.file(m["files"]["lhb_" + table])) for m in months.values()]
            where = "trade_date between ? and ?"
            params = [paths, days[0], days[-1]]
            fields = "*"
            if table != "coverage":
                fields = """* replace (strftime(received_at at time zone 'UTC','%Y-%m-%dT%H:%M:%S.%fZ') as received_at,
                  strftime(available_at at time zone 'UTC','%Y-%m-%dT%H:%M:%S.%fZ') as available_at)"""
                if symbol:
                    where += " and " + ("stock_code=?" if len(symbol) > 6 else "left(stock_code,6)=?")
                    params.append(symbol)
            cursor = db.execute(
                f"""SELECT {fields} FROM read_parquet(?,hive_partitioning=false,union_by_name=true)
                WHERE {where} ORDER BY trade_date DESC,{order}""",
                params,
            )
            names = [c[0] for c in cursor.description]
            result[table] = [dict(zip(names, row)) for row in cursor.fetchall()]
    if {str(row["trade_date"]) for row in result["coverage"]} != set(days):
        raise ValueError("lhb_coverage_days_mismatch")
    return result


def read_lhb(
    settings=None, *, day=None, symbol=None, day_from=None, day_to=None, snapshot=None, strict=False
):
    """按证券或日期读事件、席位及完整市场覆盖。每张表 attrs 含范围和实际版本。"""
    from ..config import load_settings
    from .snapshots import resolve_domain

    result = query(
        settings or load_settings(),
        day=day,
        symbol=symbol,
        first=day_from,
        last=day_to,
        refs=resolve_domain(snapshot, "lhb"),
    )
    if strict:
        from .query import expected_days, date_range

        if not result["published_days"] and not (day or (day_from and day_to)):
            raise ValueError("没有可确定查询边界的龙虎榜发布，请提供起止交易日")
        start, end = date_range(
            day or day_from or min(result["published_days"]), day or day_to or max(result["published_days"])
        )
        expected = expected_days(settings or load_settings(), start, end, snapshot)
        result.update(coverage(start, end, result["published_days"], expected=expected, strict=True))
    tables = {key: result.pop(key) for key in ("events", "seats", "coverage")}
    return {
        k: describe(
            pd.DataFrame(v) if v else pd.DataFrame(columns=list(SCHEMAS["lhb_" + k].column_map)),
            dataset=KIND,
            table=k,
            **result,
        )
        for k, v in tables.items()
    }
