"""iFinD partitions, including overlapping repairs and independently verified amounts."""

from __future__ import annotations

import pandas as pd

from ..infra.database import memory_database
from ..infra.publication import PublicationReader
from .replicas import index_inputs, index_replica


def select_refs(settings, *, pins=None, domain=None, start=None, end=None):
    if pins is None:
        from ..ths_index_store import _refs

        return _refs(settings, domain, start, end)
    return [
        r
        for r in pins["partitions"]
        if (not domain or r["domain"] == domain)
        and (not start or r["last_date"] >= start)
        and (not end or r["first_date"] <= end)
    ]


def paths_for(settings, refs):
    reader = PublicationReader(settings)
    return [str(reader.file({"path": ref["path"], "sha256": ref["digest"]})) for ref in refs]


def index_source(db, settings, items, domain, start, end):
    refs = [r for r in items if r["domain"] == domain]
    paths = paths_for(settings, refs)
    if domain != "quotes":
        sql = "select * from read_parquet(?,union_by_name=true,hive_partitioning=false) where trade_date between ? and ?"
        if domain == "breadth":
            sql += """ qualify row_number() over(partition by trade_date,index_code
                order by (status='verified') desc,observed_at desc,receipt_id desc)=1"""
        return sql, [paths, start, end]

    versions = pd.DataFrame(
        {
            "part_path": paths,
            "fetched_at": [r["fetched_at"] for r in refs],
            "receipt_id": [r["receipt_id"] for r in refs],
        }
    )
    amounts = [r for r in items if r["domain"] == "quote_amounts"]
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
        params.extend([paths_for(settings, amounts), start, end])
    else:
        cte += """, quotes as (select *, amount as hq_amount,
                   case when amount is not null then 'history_data' end as amount_source,
                   case when amount is not null then receipt_id end as amount_receipt_id from hq) """
    return cte + "select * from quotes", params


def index_rows(settings, domain, start, end, select, args=(), *, pins=None):
    from ..ths_index_store import _row_dicts

    first, last = int(start[:4]), int(end[:4])
    refs = select_refs(settings, pins=pins, start=f"{first}-01-01", end=f"{last}-12-31")
    if not any(r["domain"] == domain and r["first_date"] <= end and r["last_date"] >= start for r in refs):
        return []
    paths: list[str] = []
    for year in range(first, last + 1):
        chosen = index_inputs(refs, domain, f"{year}-01-01", f"{year}-12-31")
        if not any(r["domain"] == domain for r in chosen):
            continue
        copy = index_replica(settings, domain, year, chosen)
        if copy is None:
            paths = []
            break
        paths.append(str(copy))
    with memory_database(memory_limit="1GB") as db:
        if paths:
            sql = "select * from read_parquet(?,union_by_name=true,hive_partitioning=false) where trade_date between ? and ?"
            params = [paths, start, end]
        else:
            items = index_inputs(refs, domain, start, end)
            sql, params = index_source(db, settings, items, domain, start, end)
        name = "quotes" if domain == "quotes" else "daily"
        return _row_dicts(db.execute(f"with {name} as ({sql}) " + select, [*params, *args]))
