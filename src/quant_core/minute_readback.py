"""Read back ordinary and post prices using the opening check pinned in each immutable release."""

from collections import Counter
import duckdb

from .minute_catalog import partitions
from .minute_preferred import PREFERRED
from .minute_source import METHODS
from .published_experiments import PublicationReader


def verify_files(db, reader, manifest):
    coverage = str(reader.file(manifest["files"]["coverage"]))
    counts = {}
    for adj in METHODS:
        prices = str(reader.file(manifest["files"][adj]))
        review = manifest["inputs"].get("opening_review", {}) if adj == "plain" else {}
        codes = review.get("codes", [])
        preferred = review.get("preferred_codes", [])
        traded = "num_trades>0 and volume_native>0 and amount_native>0"
        active = f"case when preferred then volume_native>0 and amount_native>0 else ({traded}) end"
        consistent = f"(({traded}) or (volume_native=0 and amount_native=0 and num_trades=0))"
        source_error = "false"
        if preferred:
            consistent += """ or (preferred and num_trades_timing_diff and num_trades>=0 and
                          ((volume_native>0 and amount_native>0) or (volume_native=0 and amount_native=0)))"""
            source_error = """preferred and (quote_source is distinct from 'iFinD'
                             or num_trades_source is distinct from 'PandaData' or num_trades is null
                             or num_trades<0 or num_trades_timing_diff is null)"""
        extra = (
            f""" or (q.opening_check in ('first_traded_minute','{PREFERRED}') and
            (q.ifind_daily_trades is distinct from agg.trades or q.first_traded_at is distinct from agg.first_trade
             or q.leading_empty_minutes is distinct from agg.empty_at_open or agg.mixed>0))"""
            if codes
            else ""
        )
        rows, stocks, bad = db.execute(
            f"""
            with src as (select *, stock_code=any(?::varchar[]) as checked_at_trade,
                         stock_code=any(?::varchar[]) as preferred from read_parquet(?)),
            s as (select *, not checked_at_trade or ({active}) as use_price from src), agg as (
                select security_id,count(*) bars_count,count(distinct bar_time) nk,
                    first(open order by bar_time) filter(where use_price) o, max(high) filter(where use_price) h,
                    min(low) filter(where use_price) l,last(close order by bar_time) filter(where use_price) c,
                    sum(volume_shares) v,sum(amount_cny) a,count(volume_shares) nv,count(amount_cny) na,
                    sum(num_trades) trades,min(bar_time) filter(where {active}) first_trade,
                    date_diff('minute',min(bar_time),min(bar_time) filter(where {active}))
                     - case when (min(bar_time) filter(where {active}))::time >= time '13:01' then 90 else 0 end as empty_at_open,
                    countif(not ({consistent})) mixed,
                    countif(trade_date!=? or cast(bar_time as date)!=trade_date or frequency!='1m' or adjustment!=?
                         or version!=? or low<=0 or low>least(open,close) or high<greatest(open,close)
                         or ({source_error})) invalid
                from s group by security_id), q as (
                select * from read_parquet(?) where adjustment=? and status='accepted')
            select coalesce(sum(bars_count),0),count(*),countif(agg.security_id is null or q.security_id is null or bars_count!=240 or nk!=240
                or agg.invalid>0 or o is null or h is null or l is null or c is null
                or greatest(abs(o-ref_open),abs(h-ref_high),abs(l-ref_low),abs(c-ref_close))>?
                or (shares_verified and (nv!=bars_count or abs(v-day_shares)>0.000001)) or (not shares_verified and nv!=0)
                or (cny_verified and (na!=bars_count or abs(a-day_cny)>1)) or (not cny_verified and na!=0)
                {extra}) from agg full join q using(security_id)""",
            [
                codes,
                preferred,
                prices,
                manifest["trade_date"],
                adj,
                manifest["version"],
                coverage,
                adj,
                0.000001 if adj == "plain" else 0.000051,
            ],
        ).fetchall()[0]
        stats = manifest["statistics"][adj]
        if bad or rows != stats["rows"] or stocks != stats["securities"]:
            raise ValueError(
                "minute_qa_published_price_or_unit_mismatch:" + manifest["trade_date"] + ":" + adj
            )
        counts[adj] = dict(rows=rows, security_days=stocks)
    return counts


def verify_published(settings, start, end):
    reader = PublicationReader(settings)
    selected = partitions(settings, start, end)
    totals = {k: Counter() for k in METHODS}
    checked = {}
    with duckdb.connect(config={"threads": 2}) as db:
        for item in selected:
            manifest = reader.json(item["ref"])
            if (manifest["version"], manifest["trade_date"]) != (item["version"], item["day"]):
                raise ValueError("minute_qa_index_reference")
            for adj, result in verify_files(db, reader, manifest).items():
                totals[adj].update(result)
            checked[item["day"]] = item["ref"]
    return dict(
        status="verified" if selected else "no_indexed_sessions",
        range=[start, end],
        days=checked,
        indexed_days=len(checked),
        counts={k: dict(v) for k, v in totals.items()},
    )
