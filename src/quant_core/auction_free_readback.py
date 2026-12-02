"""Compare normal catalog results against every row of the preceding auction release."""
from collections import Counter, defaultdict
import csv
import hashlib
import io
from pathlib import Path
import os
from tempfile import NamedTemporaryFile

from .auction_free_review import folder
from .auction_history_sources import load_pointer
from .market_factor_store import update_pointer, write_object
from .market_month import file_reference
from .opening_auction import base_catalog, read_auction, releases
from .published_experiments import PublicationReader


def pending_list(settings,root,rows):
    buf=io.StringIO(newline="")
    table=csv.writer(buf)
    table.writerow(("交易日","证券代码","智能选股原报股数","最后复核接口","复核结果","专用字段返回股数"))
    methods={"date_sequence":"日期序列","basic_data_service":"基础数据","high_frequency":"09:30 原始行情"}
    labels={"blank":"回包字段为空","missing_field":"回包缺字段","missing_code":"未返回该证券",
            "invalid":"字段值无效","dedicated_conflict":"专用来源分歧",
            "daily_or_identity_unverified":"日线或证券身份待核"}
    for day,code,shown,ch,outcome,raw in rows:
        table.writerow((day,code,shown,methods[ch],labels[outcome],raw))
    data=buf.getvalue().encode("utf-8-sig")
    directory=root/"readback"
    directory.mkdir(parents=True,exist_ok=True)
    path=directory/("pending-"+hashlib.sha256(data).hexdigest()[:16]+".csv")
    if not path.exists():
        with NamedTemporaryFile(dir=directory,delete=False) as tmp:
            tmp.write(data)
        try:
            os.replace(tmp.name,path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    ref=file_reference(settings,path)
    if ref["sha256"]!=hashlib.sha256(data).hexdigest():
        raise ValueError("free_review_pending_file_changed")
    return ref


def verify_rows(settings,summary):
    reader=PublicationReader(settings)
    root=folder(settings)
    new=reader.json(summary["acceptance"])
    old=reader.json(summary["parent"])
    active=releases(settings)
    if any(active[d]["ref"]!=ref for d,ref in new["manifests"].items()):
        raise ValueError("different_free_review_catalog")
    pointer=root/"readback_latest.json"
    if pointer.is_file():
        saved=reader.json(load_pointer(pointer))
        if saved["acceptance"]==summary["acceptance"] and "pending_file" in saved:
            return saved
    compare=("security_id","auction_price","auction_volume_shares","auction_amount_cny","price_basis",
             "status","source","source_channel","received_at","provider_available_at","amount_basis",
             "raw_sha256","confirmation_sha256")
    evidence=("screen_volume_as_reported","screen_amount_as_reported","screen_raw_sha256",
              "named_review_outcome","named_review_raw_sha256")
    different=" or ".join(f"a.{k} is distinct from b.{k}" for k in compare)
    lost_evidence=" or ".join(f"a.{k} is distinct from b.{k}" for k in evidence)
    months=defaultdict(list)
    for d,ref in old["manifests"].items():
        months[d[:7]].append((d,str(reader.file(reader.json(ref)["data"]))))
    counts=Counter()
    examples={}
    with base_catalog(settings) as db:
        db.execute("set threads=3")
        for pairs in months.values():
            dates,files=zip(*sorted(pairs))
            sql=f"""with a as (select * from read_parquet(?,union_by_name=true) union all by name
                                  select null::varchar named_review_outcome,null::varchar named_review_raw_sha256 where false),
                     b as (select * from auction_base_daily where trade_date between ? and ?)
                    select count(*) roster,countif(b.stock_code is null) missing,
                        countif(a.status in ('no_trade','traded')) old_usable,
                        countif(a.status in ('no_trade','traded') and ({different})) old_changed,
                        countif(b.free_review_outcome is null and ({different})) outside_changed,
                        countif({lost_evidence}) lost_evidence,
                        countif(b.free_review_outcome is not null) reviewed,
                        countif(b.free_review_outcome is not null and
                            (a.status in ('no_trade','traded') or a.auction_volume_shares is not null or
                            try_cast(a.screen_volume_as_reported as decimal(22,4)) not between 1 and 10000)) off_target,
                        countif(b.free_review_outcome in ('zero','positive_agrees','positive_revised') and
                            (b.auction_volume_shares is distinct from b.free_reported_volume_shares or
                             b.raw_sha256 is distinct from b.free_review_raw_sha256 or
                             b.source_channel is distinct from b.free_review_channel or
                             (b.status='no_trade' and (b.auction_volume_shares!=0 or b.auction_amount_cny!=0
                                                     or b.amount_basis!='zero_from_reported_volume')) or
                             (b.status='traded' and (b.auction_amount_cny!=b.auction_volume_shares*b.auction_price
                                                     or b.amount_basis!='shares_times_unadjusted_open')))) bad_pair
                    from a left join b using(trade_date,stock_code)"""
            result=db.execute(sql,[list(files),dates[0],dates[-1]])
            # Months outside the review can have NULL for every value of a new column.
            counts.update({column[0]:value or 0 for column,value in zip(result.description,result.fetchone())})
        data=db.execute("""select free_review_outcome,count(*),min(trade_date::varchar||'/'||stock_code)
                        from auction_base_daily where free_review_outcome is not null group by 1""").fetchall()
        pending=db.execute("""select trade_date::varchar,stock_code,screen_volume_as_reported,free_review_channel,
                              free_review_outcome,free_reported_volume_shares from auction_base_daily
                              where free_review_outcome is not null and auction_volume_shares is null
                              order by trade_date,stock_code""").fetchall()
    if (any(counts[k] for k in ("missing","old_changed","outside_changed","lost_evidence","off_target","bad_pair"))
            or counts["roster"]!=old["expected"] or counts["old_usable"]!=old["usable"]
            or counts["reviewed"]!=summary["target"] or {k:n for k,n,_ in data}!=summary["counts"]
            or len(pending)!=summary["target"]-summary["new_zero"]-summary["new_positive"]):
        raise ValueError("free_review_catalog_preservation_mismatch "+str(dict(counts)))
    for label,_,key in data:
        day,code=key.split("/")
        row,=read_auction(settings,new["manifests"][day],code)
        examples[label]=dict(day=day,code=code,source=row["free_review_channel"],screen=row["screen_volume_as_reported"],
                             shares=row["auction_volume_shares"],raw_shares=row["free_reported_volume_shares"],
                             amount=None if row["auction_amount_cny"] is None else str(row["auction_amount_cny"]))
    result=dict(acceptance=summary["acceptance"],preservation=dict(counts),examples=examples,
                pending_days=dict(Counter(row[0] for row in pending)),
                pending_file=pending_list(settings,root,pending) if pending else None)
    update_pointer(pointer,write_object(settings,root/"readback",result))
    return result
