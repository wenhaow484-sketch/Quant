"""Publish saved stock-screen quotes on the pending roster, with separate verification status."""
import pandas as pd

from .auction_enterprise_publish import folder as enterprise_folder
from .auction_history_sources import load_pointer, screen_rows
from .auction_named_review import review_folder
from .bulk_month import fingerprint
from .lake import quote, utc_now
from .locking import exclusive_catalog_lock, exclusive_file_lock
from .market_factor_store import update_pointer, write_object
from .market_month import file_reference
from .minute_quality import immutable_parquet
from .minute_source import day_reference
from .opening_auction import KIND, base_catalog, catalog, refresh_auction_views, releases, screen_publication
from .published_experiments import PublicationReader


METHOD = "unreviewed_screener_volume_times_unadjusted_open_v1"


def folder(settings):
    return settings.reports / KIND / "screen_provisional"


def load_evidence(db, settings, reader, active):
    groups = db.execute("""select trade_date::varchar,screen_raw_sha256,list(stock_code order by stock_code)
        from scope where screen_volume_as_reported is not null group by 1,2 order by 1,2""").fetchall()
    db.execute("""create temp table raw_screen(day date,code varchar,shares varchar,cash varchar,
        digest varchar,received timestamptz)""")
    db.execute("""create temp table daily_values(trade_date date,stock_code varchar,security_id varchar,
        identity_warning boolean,is_suspended boolean,opening decimal(22,8),day_volume decimal(26,4),
        day_amount decimal(30,4))""")
    sources, paths, bases, records = {}, {}, {}, []
    previous_day = None

    def flush():
        if records:
            frame=pd.DataFrame.from_records(records,columns=["day","code","shares","cash","digest","received"])
            db.register("raw_block",frame)
            db.execute("insert into raw_screen select * from raw_block")
            db.unregister("raw_block")
            records.clear()

    for day,digest,codes in groups:
        if day != previous_day:
            manifest=reader.json(active[day])
            refs={r["sha256"]:r for r in manifest["raw"]}
            source=manifest["daily_source"]
            bases[day]=fingerprint(source)
            if source["kind"]=="closing":
                # The closing baseline carries its stable security identity in a separate file.
                frame=day_reference(settings,day,source)
                db.register("closing_day",frame)
                db.execute("""insert into daily_values select trade_date,stock_code,security_id,identity_warning,
                    is_suspended,open,volume_shares,amount_cny from closing_day""")
                db.unregister("closing_day")
            else:
                key=source["daily"]["sha256"]
                if key not in paths:
                    paths[key]=reader.file(source["daily"]).as_posix()
                sources[day]=paths[key]
            previous_day=day
        raw=reader.json(refs[digest])
        values=screen_rows(raw,day)
        for code in codes:
            volume,cash=values[code]
            records.append((day,code,str(volume) if volume is not None else None,
                            str(cash) if cash is not None else None,digest,raw["received_at"]))
        if len(records)>=60000:
            flush()
    flush()
    if paths:
        db.register("date_files",pd.DataFrame(sources.items(),columns=["day","path"]))
        db.execute("""insert into daily_values select d.trade_date,d.stock_code,d.security_id,d.identity_warning,
            d.is_suspended,d.open,d.volume_shares,d.amount_cny from
            read_parquet(?,filename=true,union_by_name=true,hive_partitioning=false) d join date_files f
            on d.trade_date=f.day::date and replace(d.filename,chr(92),'/')=f.path""",[list(paths.values())])
    return bases


def prepare(settings, base_ref, roster):
    reader = PublicationReader(settings)
    base = reader.json(base_ref)
    root = folder(settings)
    root.mkdir(parents=True,exist_ok=True)
    output = settings.core / KIND / "screen_provisional"
    output.mkdir(parents=True,exist_ok=True)
    with base_catalog(settings) as db:
        db.execute("set threads=4")
        db.execute("""create temp table scope as select a.* from read_parquet(?) r
            join auction_base_daily a on a.trade_date=r.day::date and a.stock_code=r.code
            where a.auction_volume_shares is null and a.auction_amount_cny is null""",
            [str(reader.file(roster))])
        total,unique,quoted=db.execute("""select count(*),count(distinct (trade_date,stock_code)),
            count(screen_volume_as_reported) from scope""").fetchone()
        if total!=unique:
            raise ValueError("duplicate_pending_auction_key")
        bases=load_evidence(db,settings,reader,base["manifests"])
        db.register("basis",pd.DataFrame(bases.items(),columns=["day","daily_basis"]))
        db.execute("""create temp table checks as select s.trade_date,s.stock_code,s.security_id,
            s.status original_status,s.screen_raw_sha256,b.daily_basis,
            try_cast(r.shares as decimal(34,10)) raw_shares,try_cast(r.cash as decimal(34,10)) raw_cash,
            try_cast(r.shares as bigint) shares,d.opening,d.day_volume,d.day_amount,
            d.security_id as daily_security,d.identity_warning,d.is_suspended,
            (r.code is not null and s.source_channel='smart_stock_picking' and s.raw_sha256=r.digest
             and s.screen_raw_sha256=r.digest and s.received_at=r.received
             and s.confirmation_sha256 is null
             and raw_shares is not distinct from try_cast(s.screen_volume_as_reported as decimal(34,10))
             and raw_cash is not distinct from try_cast(s.screen_amount_as_reported as decimal(34,10))) reproduced
            from scope s join raw_screen r on s.trade_date=r.day and s.stock_code=r.code
            left join daily_values d using(trade_date,stock_code) join basis b on b.day::date=s.trade_date""")
        n,distinct_keys,broken=db.execute("""select count(*),count(distinct (trade_date,stock_code)),
            countif(reproduced is not true or daily_security is null) from checks""").fetchone()
        if (n,distinct_keys,broken)!=(quoted,quoted,0):
            raise ValueError("screen_or_daily_evidence_does_not_match_frozen_roster")
        db.execute("""create temp table calculated as select *,
            case when shares>0 then cast(opening as decimal(18,4)) end as price,
            cast(case when shares=0 then 0 else opening*shares end as decimal(24,2)) as cash,
            case when original_status not in ('screen_only_unconfirmed','screen_amount_unverified') then 'other_source_or_conflict'
                 when is_suspended or identity_warning or security_id is distinct from daily_security then 'security_or_suspension'
                 when raw_shares is null or raw_shares<0 or raw_shares!=shares then 'invalid_share_count'
                 when shares>0 and (opening is null or opening<=0 or opening!=round(opening,2)) then 'opening_price_unavailable'
                 when shares>day_volume or cash>day_amount+1 then 'exceeds_daily_turnover'
                 else 'accepted' end outcome from checks""")
        counts=dict(db.execute("select outcome,count(*) from calculated group by 1").fetchall())
        result="""select trade_date,stock_code,security_id,screen_raw_sha256,daily_basis,original_status,
               shares,price,cash,(raw_cash is distinct from cash) amount_differs
               from calculated where outcome='accepted'"""
        file=immutable_parquet(db,result+" order by trade_date,stock_code",output/"auction")
        # Compare both directions against the computed rows before registering the persisted file.
        stored=f"select * from read_parquet({quote(file)},hive_partitioning=false)"
        if db.execute(f"select exists (({result} except all {stored}) union all ({stored} except all {result}))").fetchone()[0]:
            raise ValueError("screen_supplement_disk_readback_failed")
        details=db.execute(f"""select count(*),count(distinct trade_date),countif(shares=0),
            countif(amount_differs),countif(original_status='screen_amount_unverified'),
            countif(trade_date>=date '2021-12-01') from ({stored})""").fetchone()
        added,days,zero,different,prior_amount_flag,recent=details
        if added!=counts.get("accepted",0) or sum(counts.values())!=quoted:
            raise ValueError("unaccounted_screen_outcomes")
        withheld=dict(db.execute("""select status,count(*) from scope where screen_volume_as_reported is null
            group by 1""").fetchall())
        if sum(withheld.values())!=total-quoted:
            raise ValueError("unaccounted_missing_quotes")
    return dict(method=METHOD,created=utc_now(),base=base_ref,roster=roster,data=file_reference(settings,file),
                daily_bases=bases,expected=base["expected"],verified=base["usable"],target=total,
                quoted=quoted,added=added,unknown=total-added,days=days,zero=zero,amount_differs=different,
                prior_amount_flag=prior_amount_flag,recent=recent,early=added-recent,outcomes=counts,
                missing_sources=withheld)


def verify_view(db, settings, report, ref):
    path=PublicationReader(settings).file(report["data"])
    n,bad=db.execute("""select count(*),countif(a.stock_code is null or a.status is distinct from 'screen_provisional'
        or a.verification_status is distinct from 'screen_unverified' or a.screen_publication_sha256 is distinct from ?
        or a.source_channel is distinct from 'smart_stock_picking' or a.confirmation_sha256 is not null
        or a.raw_sha256 is distinct from p.screen_raw_sha256 or a.auction_price is distinct from p.price
        or a.auction_volume_shares is distinct from p.shares or a.auction_amount_cny is distinct from p.cash
        or a.screen_amount_differs is distinct from p.amount_differs or a.screen_prior_status is distinct from p.original_status)
        from read_parquet(?) p left join opening_auction_daily a using(trade_date,stock_code)""",[ref["sha256"],str(path)]).fetchone()
    counts=dict(db.execute("select verification_status,count(*) from opening_auction_daily group by 1").fetchall())
    if ((n,bad)!=(report["added"],0) or counts.get("verified",0)!=report["verified"]
        or counts.get("screen_unverified",0)!=n or sum(counts.values())!=report["expected"]):
        raise ValueError("screen_quotes_failed_formal_readback")
    return counts


def publish(settings):
    reader=PublicationReader(settings)
    root=folder(settings)
    parent_pointer=review_folder(settings).parent/"published_latest.json"
    with exclusive_file_lock(root/"publish.lock",timeout=60):
        base_ref=load_pointer(parent_pointer)["ref"]
        plan=reader.json(load_pointer(enterprise_folder(settings)/"plan.json"))
        roster=plan["roster"]
        prepared=root/"prepared.json"
        ref=load_pointer(prepared) if prepared.exists() else None
        report=reader.json(ref) if ref else {}
        if report.get("base")!=base_ref or report.get("roster")!=roster or report.get("method")!=METHOD:
            report=prepare(settings,base_ref,roster)
            ref=write_object(settings,root/"releases",report)
            update_pointer(prepared,ref)
        with exclusive_file_lock(settings.state/(KIND+".publish.lock"),timeout=120):
            if load_pointer(parent_pointer)["ref"]!=base_ref:
                raise ValueError("base_changed_before_screen_publication")
            referenced=reader.json(base_ref)["manifests"]
            live=releases(settings)
            if any(live.get(day,{}).get("ref")!=m for day,m in referenced.items()):
                raise ValueError("base_partitions_changed_before_screen_publication")
            with exclusive_catalog_lock(settings.state / (KIND + ".duckdb")), catalog(settings,False) as db:
                db.execute("set threads=4")
                db.begin()
                db.execute("""create table if not exists auction_screen_release(
                    slot integer primary key check(slot=1), manifest_path varchar,sha256 varchar,data_path varchar)""")
                db.execute("""create table if not exists auction_screen_daily_basis(
                    trade_date date primary key,daily_basis varchar not null)""")
                current=screen_publication(db)
                if not current or current["sha256"]!=ref["sha256"]:
                    db.execute("insert or replace into auction_screen_release values(1,?,?,?)",
                               [ref["path"],ref["sha256"],report["data"]["path"]])
                    db.register("screen_basis",pd.DataFrame(report["daily_bases"].items(),columns=["day","digest"]))
                    db.execute("insert or replace into auction_screen_daily_basis select day::date,digest from screen_basis")
                    refresh_auction_views(settings,db)
                counts=verify_view(db,settings,report,ref)
                db.commit()
        update_pointer(root/"published_latest.json",dict(ref=ref,verified_at=utc_now(),counts=counts))
    return {k:v for k,v in report.items() if k not in ("daily_bases","data","base","roster")} | {"coverage":counts}
