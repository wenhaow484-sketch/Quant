"""Price and unit checks at the grain of one frozen security, session and adjustment."""

from __future__ import annotations

import json
import os
from pathlib import Path
import uuid

import duckdb
import pandas as pd

from .infra.hashing import fingerprint
from .infra.artifacts import json_new, utc_now
from .infra.parquet import quote
from .infra.hashing import sha256
from .infra.artifacts import file_reference
from .minute_source import DAILY_POST, KIND, METHODS, PRICE
from .infra.publication import PublicationReader

CONTRACT = "minute-ohlc-v1"
QUALITY_SHA = sha256(Path(__file__))
SUSPENDED = {"suspended_no_rows", "suspended_zero_bars"}


def receipt_files(settings, records, method):
    reader = PublicationReader(settings)
    requests = []
    invalid = set()
    raw_rows = 0
    for ref in records:
        receipt = reader.json(ref)
        if receipt["method"] != method:
            raise ValueError("minute_receipt_method_mismatch")
        path = reader.file(receipt["data"]).as_posix()
        raw_rows += receipt["rows"]
        if receipt.get("missing_fields"):
            invalid.update(receipt["params"]["symbol"])
            continue
        if not receipt["rows"]:
            continue
        requests.extend((path, symbol) for symbol in receipt["params"]["symbol"])
    frame = pd.DataFrame(requests, columns=["source_file", "stock_code"], dtype="str")
    frame.attrs["invalid_codes"] = invalid
    frame.attrs["raw_rows"] = raw_rows
    return frame


def load_comparison(db, files, day):
    if files.empty:
        db.execute(
            "create temp table post_daily(stock_code varchar,n bigint,"
            + ",".join(k + " double" for k in PRICE)
            + ")"
        ).fetchall()
        return
    paths = files.source_file.unique().tolist()
    db.register("daily_requested", files)
    db.execute(
        """create temp table post_daily as
        select symbol stock_code, count(*) n, first(open) as open, first(high) as high,
               first(low) as low, first(close) as close
        from read_parquet(?,filename=true,hive_partitioning=false) r join daily_requested q
        on q.source_file=replace(r.filename,chr(92),'/') and q.stock_code=r.symbol
        where r.date=? group by symbol""",
        [paths, day.replace("-", "")],
    ).fetchall()


def read_bars(db, files, day):
    if files.empty:
        db.execute(
            """create or replace temp table bars(stock_code varchar,bar_time timestamp,
            open double, high double, low double, close double,volume_native double,amount_native double,
            num_trades double,session_ok boolean,value_ok boolean,batch_ok boolean,source_unordered boolean)"""
        ).fetchall()
        return
    db.register("requested", files)
    db.execute(
        """create or replace temp table bars as
        with src as (
            select r.symbol stock_code,try_cast(r.datetime as timestamp) bar_time,
                   r.date date_text,r.minute minute_text,r.open,r.high,r.low,r.close,
                   r.volume volume_native,r.amount amount_native,r.num_trades,
                   r.file_row_number,r.filename,q.stock_code is not null and r.date=? as request_ok
            from read_parquet(?,filename=true,file_row_number=true,hive_partitioning=false) r
            left join requested q on q.source_file=replace(r.filename,chr(92),'/') and q.stock_code=r.symbol
        ), checked as (
            select *, lag(bar_time) over(partition by filename,stock_code order by file_row_number) previous,
                   bool_and(coalesce(request_ok,false)) over(partition by filename) batch_ok
            from src
        )
        select stock_code,bar_time,open,high,low,close,volume_native,amount_native,num_trades,
          coalesce(strftime(bar_time,'%Y%m%d')=date_text and strftime(bar_time,'%H%M%S')=minute_text
              and date_trunc('minute',bar_time)=bar_time and
              (cast(bar_time as time) between time '09:31' and time '11:30' or
               cast(bar_time as time) between time '13:01' and time '15:00'),false) session_ok,
          coalesce(isfinite(open) and isfinite(high) and isfinite(low) and isfinite(close) and low>0 and
               low<=least(open,close) and high>=greatest(open,close) and
               isfinite(volume_native) and volume_native>=0 and isfinite(amount_native) and amount_native>=0
               and isfinite(num_trades) and num_trades>=0 and num_trades=trunc(num_trades),false) value_ok,
          batch_ok, coalesce(bar_time<previous,false) source_unordered
        from checked""",
        [day.replace("-", ""), files.source_file.unique().tolist()],
    ).fetchall()


def measure(db, day, adjustment, failed, invalid=()):
    db.register("failed_codes", pd.DataFrame({"stock_code": pd.Series(sorted(failed), dtype="str")}))
    db.register("invalid_codes", pd.DataFrame({"stock_code": pd.Series(sorted(invalid), dtype="str")}))
    daily = "d" if adjustment == "plain" else "p"
    ref_columns = ",".join(f"{daily}.{k} ref_{k}" for k in PRICE)
    price_known = " and ".join(f"isfinite(ref_{k}) and ref_{k}>0" for k in PRICE)
    difference = ",".join(f"abs(m_{k}-ref_{k})" for k in PRICE)
    direct_ok = "true" if adjustment == "plain" else "coalesce(p.n=1,false)"
    tolerance = 0.000001 if adjustment == "plain" else 0.000051
    db.execute(
        f"""create or replace temp table checked as
      with agg as (
        select stock_code,count(*) n,count(distinct bar_time) n_times,min(bar_time) first_time,max(bar_time) last_time,
               bool_and(batch_ok) batch_ok,bool_and(session_ok) session_ok,bool_and(value_ok) value_ok,
               bool_or(source_unordered) source_unordered,bool_and(volume_native=trunc(volume_native)) integral_volume,
               first(open order by bar_time) m_open,max(high) m_high,
               min(low) m_low,last(close order by bar_time) m_close,
               sum(volume_native) sum_vol,sum(amount_native) sum_amt,sum(num_trades) sum_trades
        from bars group by stock_code
      ), paired as (
        select d.stock_code,d.security_id,cast(? as date) trade_date,? adjustment,'1m' frequency,d.is_suspended,
               d.identity_warning,d.units_verified,d.volume_shares day_shares,d.amount_cny day_cny,
               d.open_post frozen_open_post,d.close_post frozen_close_post,{ref_columns},{direct_ok} direct_ok,
               f.stock_code is not null request_failed,i.stock_code is not null invalid_schema,a.* exclude(stock_code)
        from day_ref d left join agg a using(stock_code) left join post_daily p using(stock_code)
        left join failed_codes f using(stock_code) left join invalid_codes i using(stock_code)
      ), compared as (
        select *,greatest({difference}) price_error,
               m_open/nullif(frozen_open_post,0) open_to_frozen_post,m_close/nullif(frozen_close_post,0) close_to_frozen_post,
               abs(sum_vol-day_shares) volume_error,abs(sum_amt-day_cny) amount_error
        from paired
      )
      select *,case
        when identity_warning or security_id is null then 'identity_warning'
        when request_failed then 'request_failed'
        when invalid_schema then 'invalid_source_schema'
        when n is null and is_suspended then 'suspended_no_rows'
        when n is null then 'vendor_no_rows'
        when not batch_ok then 'wrong_request_membership'
        when n!=n_times then 'duplicate_or_invalid_timestamp'
        when not session_ok then 'unexpected_session'
        when n!=240 then 'incomplete_session'
        when not value_ok then 'invalid_bar_values'
        when is_suspended and sum_vol=0 and sum_amt=0 and sum_trades=0 then 'suspended_zero_bars'
        when is_suspended then 'suspended_activity_conflict'
        when sum_vol=0 and sum_amt=0 and sum_trades=0 then 'zero_activity_unconfirmed'
        when not (direct_ok and coalesce(({price_known}),false)) then 'daily_ohlc_unavailable'
        when price_error>{tolerance} then 'daily_price_difference'
        when adjustment='post' and not coalesce(isfinite(frozen_open_post) and isfinite(frozen_close_post)
                 and frozen_open_post>0 and frozen_close_post>0,false) then 'frozen_post_unavailable'
        when adjustment='post' and greatest(abs(m_open-frozen_open_post),abs(m_close-frozen_close_post))>{tolerance}
             then 'frozen_post_difference'
        else 'accepted' end status,
        coalesce(adjustment='plain' and units_verified and volume_error<=0.000001 and integral_volume,false) shares_verified,
        coalesce(adjustment='plain' and units_verified and amount_error<=1,false) cny_verified
      from compared""",
        [day, adjustment],
    ).fetchall()


def immutable_parquet(db, query, path):
    tmp = path.with_name(".partial-" + uuid.uuid4().hex + ".parquet")
    try:
        db.execute(
            f"COPY ({query}) TO {quote(tmp)} (FORMAT PARQUET,COMPRESSION ZSTD,ROW_GROUP_SIZE 12288)"
        ).fetchall()
        digest = sha256(tmp)
        target = path.with_name(path.stem + "-" + digest + ".parquet")
        if target.exists():
            if sha256(target) != digest:
                raise ValueError("minute_output_hash_conflict")
        else:
            os.rename(tmp, target)
        return target
    finally:
        tmp.unlink(missing_ok=True)


def verify_partition(settings, manifest):
    reader = PublicationReader(settings)
    for ref in manifest["files"].values():
        reader.file(ref)
    return manifest


def publish_day(settings, day, source, frame, records, comparisons, failed):
    inputs = dict(
        contract=CONTRACT,
        quality_sha256=QUALITY_SHA,
        day=day,
        source=source,
        raw=records,
        daily_post=comparisons,
        failed={k: sorted(v) for k, v in failed.items()},
    )
    version = fingerprint(inputs)
    root = settings.core / KIND / day[:7] / day / version
    root.mkdir(parents=True, exist_ok=True)
    manifest = root / "manifest.json"
    if manifest.exists():
        return file_reference(settings, manifest), verify_partition(
            settings, json.loads(manifest.read_bytes())
        )
    files, statistics = {}, {}
    with duckdb.connect() as db:
        db.execute("set threads=2").fetchall()
        db.register("day_ref", frame)
        load_comparison(db, receipt_files(settings, comparisons, DAILY_POST), day)
        for adj, method in METHODS.items():
            requested = receipt_files(settings, records[adj], method)
            read_bars(db, requested, day)
            measure(db, day, adj, failed[adj], requested.attrs["invalid_codes"])
            if adj == "plain":
                db.execute("create temp table coverage as select * from checked")
            else:
                db.execute("insert into coverage by name select * from checked")
            query = f"""select c.security_id,b.stock_code,c.trade_date,b.bar_time,c.adjustment,c.frequency,
                {quote(version)} as version,b.open,b.high,b.low,b.close,b.volume_native,b.amount_native,
                cast(b.num_trades as bigint) num_trades,
                case when c.shares_verified then b.volume_native end volume_shares,
                case when c.cny_verified then b.amount_native end amount_cny
                from bars b join checked c using(stock_code) where c.status='accepted'
                order by c.security_id,b.bar_time"""
            target = immutable_parquet(db, query, root / (adj + ".parquet"))
            counts = dict(db.execute("select status,count(*) from checked group by status").fetchall())
            actual, ids = db.execute(
                "select count(*),count(distinct security_id) from read_parquet(?)", [str(target)]
            ).fetchall()[0]
            if sum(counts.values()) != len(frame) or ids != counts.get("accepted", 0) or actual != 240 * ids:
                raise ValueError("minute_publication_count_mismatch")
            files[adj] = file_reference(settings, target)
            statistics[adj] = dict(
                rows=actual,
                securities=ids,
                expected=len(frame),
                coverage=counts,
                shares_verified=db.execute(
                    "select count(*) from checked where status='accepted' and shares_verified"
                ).fetchall()[0][0],
                cny_verified=db.execute(
                    "select count(*) from checked where status='accepted' and cny_verified"
                ).fetchall()[0][0],
                raw_rows=requested.attrs["raw_rows"],
                unmatched_rows=db.execute(
                    """select count(*) from bars b anti join day_ref d
                    on d.stock_code=b.stock_code"""
                ).fetchall()[0][0],
            )
        target = immutable_parquet(
            db,
            "select *, " + quote(version) + " as version from coverage order by stock_code,adjustment",
            root / "coverage.parquet",
        )
        files["coverage"] = file_reference(settings, target)
    result = dict(
        version=version,
        trade_date=day,
        inputs=inputs,
        files=files,
        statistics=statistics,
        published_at=utc_now(),
    )
    json_new(manifest, result)
    return file_reference(settings, manifest), result
