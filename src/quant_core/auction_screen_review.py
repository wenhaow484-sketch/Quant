"""Freeze and collect the December sample of previously unconfirmed screener quotes."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from itertools import zip_longest
import sqlite3

import duckdb
import pandas as pd

from .auction_free_capture import enqueue, initialize_ledger, run_queue
from .auction_free_review import BASIC, DS, HF, FIRST, LAST, folder as free_folder
from .auction_gap_review import folder as gap_folder
from .auction_history_sources import load_pointer
from .auction_named_review import review_folder
from .ifind_auction_job import BATCH, CHINA, Client
from .lake import utc_now
from .locking import exclusive_file_lock
from .market_factor_store import update_pointer, write_object
from .market_month import file_reference
from .minute_quality import immutable_parquet
from .opening_auction import KIND, base_catalog, releases
from .published_experiments import PublicationReader


# December's remaining daily cells reconciled to the original response ledgers.
LIMITS = {BASIC: 190518, DS: 196005, HF: 65632}
POPULATION = 1423838
RECENT = "2025-12-01"
OMITTED_DAY = "2024-04-18"
SEED = "auction-screen-volume-20261201-v1"


def folder(settings):
    return settings.reports / KIND / "screen_review_20261201"


def active_child(settings, parent):
    pointer = folder(settings) / "acceptance_latest.json"
    if not pointer.is_file():
        return parent
    item = PublicationReader(settings).json(load_pointer(pointer))
    if item["parent"] != parent:
        raise ValueError("screen_sample_does_not_extend_expected_publication")
    from .auction_enterprise_publish import active_child as enterprise_child
    return enterprise_child(settings,item["acceptance"])


def allocation(populations, seats):
    """Proportional stratified sample with integer seats and stable tie breaks."""
    total = sum(populations.values())
    if not 0 < seats <= total:
        raise ValueError("sample_larger_than_population")
    counts = {h: seats * n // total for h, n in populations.items()}
    by_remainder = sorted(counts, key=lambda h: (-(populations[h] * seats % total), h))
    for h in by_remainder[:seats - sum(counts.values())]:
        counts[h] += 1
    return counts


def freeze(settings, reader):
    root = folder(settings)
    pointer = root / "plan.json"
    if pointer.is_file():
        ref = load_pointer(pointer)
        return ref, reader.json(ref)
    prior = reader.json(load_pointer(gap_folder(settings) / "acceptance_latest.json"))["acceptance"]
    if prior != load_pointer(review_folder(settings).parent / "published_latest.json")["ref"]:
        raise ValueError("screen_review_requires_current_gap_publication")
    manifests = reader.json(prior)["manifests"]
    active = releases(settings)
    files, mapping = {}, []
    for day, ref in sorted(manifests.items()):
        if not FIRST <= day <= LAST or day == OMITTED_DAY:
            continue
        if active[day]["ref"] != ref:
            raise ValueError("auction_catalog_changed_before_sampling")
        daily = reader.json(ref)["daily_source"]["daily"]
        if daily["sha256"] not in files:
            files[daily["sha256"]] = reader.file(daily).as_posix()
        mapping.append((day, files[daily["sha256"]]))
    scope = pd.DataFrame(mapping, columns=["d", "file"])
    with base_catalog(settings) as db:
        db.execute("set threads=4")
        db.register("date_sources", scope)
        db.execute("""create temp table candidates as
            with daily as (select x.trade_date,x.stock_code,x.is_suspended from
              read_parquet(?,filename=true,hive_partitioning=false,union_by_name=true) x
              join date_sources ds on x.trade_date=ds.d::date and replace(x.filename,chr(92),'/')=ds.file),
            eligible as (select a.trade_date::varchar as day,a.stock_code as code,
              try_cast(a.screen_volume_as_reported as decimal(25,4)) as shown
              from auction_base_daily a join daily d using(trade_date,stock_code)
              where d.is_suspended=false and a.status='screen_only_unconfirmed' and
              a.auction_volume_shares is null and a.auction_amount_cny is null)
            select *,substr(day,1,4)||'/'||case when shown=0 then '0'
                 when shown<=50000 then '10001-50000' when shown<=100000 then '50001-100000'
                 else '100001+' end as stratum from eligible""", [list(files.values())])
        n, distinct, invalid = db.execute("""select count(*),count(distinct (day,code)),
            countif(shown is null or shown<0 or shown!=trunc(shown) or shown between 1 and 10000)
            from candidates""").fetchone()
        if n != POPULATION or distinct != n or invalid:
            raise ValueError(f"changed_screener_only_scope: {n}, {distinct}, {invalid}")
        groups = db.execute("select day>=? as recent,stratum,count(*) from candidates group by 1,2",
                            [RECENT]).fetchall()
        older = {h: size for recent, h, size in groups if not recent}
        quotas = allocation(older, LIMITS[BASIC] + LIMITS[DS])
        strata = [dict(recent=recent, stratum=h, population=size, sample=size if recent else quotas[h])
                  for recent, h, size in sorted(groups)]
        if sum(r["sample"] for r in strata if r["recent"]) != LIMITS[HF]:
            raise ValueError("one_year_screener_scope_changed")
        db.register("strata", pd.DataFrame(strata))
        # Fix the sample before observing any reference price or volume.
        sql = f"""with ranked as (
              select c.*,day>='{RECENT}' as recent,row_number() over(partition by recent,c.stratum
                order by md5('{SEED}|'||day||'|'||code),day,code) as rn,s.sample
              from candidates c join strata s on c.stratum=s.stratum and (day>='{RECENT}')=s.recent),
            selected as (select day,code,shown::bigint as shown,stratum,recent,
              row_number() over(partition by recent order by day,code) as ix from ranked where rn<=sample)
            select day,code,shown,stratum,recent,case when recent then '{HF}'
              when ix<={LIMITS[BASIC]} then '{BASIC}' else '{DS}' end as channel
            from selected order by day,code"""
        path = immutable_parquet(db, sql, root / "roster.parquet")
        counts = dict(db.execute("select channel,count(*) from read_parquet(?) group by channel", [str(path)]).fetchall())
        days = db.execute("select count(distinct day) from read_parquet(?)", [str(path)]).fetchone()[0]
    if counts != LIMITS:
        raise ValueError("wrong_sample_endpoint_allocation")
    plan = dict(parent=prior, data=file_reference(settings,path), target=sum(counts.values()), days=days,
                seed=SEED, strata=strata, population=n, limits=counts, recent_from=RECENT,
                first=FIRST, last=LAST, excluded_day=OMITTED_DAY)
    ref = write_object(settings, root / "plans", plan)
    update_pointer(pointer, ref)
    return ref, plan


def check_quota(settings, reader, ref, plan):
    root = folder(settings)
    pointer = root / "pilot.json"
    if pointer.exists():
        evidence = reader.json(load_pointer(pointer))
        if evidence["plan"] != ref:
            raise ValueError("quota_bound_to_different_screener_sample")
        return evidence
    last = reader.json(load_pointer(free_folder(settings) / "acceptance_latest.json"))
    gap = reader.json(load_pointer(gap_folder(settings) / "acceptance_latest.json"))
    alias = reader.json(gap["alias"])
    pilot = reader.json(load_pointer(free_folder(settings) / "pilot.json"))
    spent = Counter(last["billed"])
    spent[BASIC] += gap["billed"]
    for ch, raw in alias["receipts"].items():
        spent[ch] += reader.json(raw)["response"]["dataVol"]
    if any(pilot["limits"][ch] - spent[ch] != plan["limits"][ch] for ch in (DS,BASIC)):
        raise ValueError(f"daily_cell_ledgers_changed: {dict(spent)}")
    client = Client()
    client.http.trust_env = False
    try:
        live = client.request("get_data_volume", {})["tables"]
    finally:
        client.http.close()
    if (live["BasicDataStat"]["usage"] != spent[BASIC]+spent[DS] or
            live["QuotesDataStat"]["usage"] + plan["limits"][HF] > pilot["limits"][HF]):
        raise ValueError("account_usage_changed_before_capture")
    evidence = dict(plan=ref, checked=utc_now(), prior=spent, balances=live, limits=plan["limits"],
                    policies=load_pointer(free_folder(settings) / "pilot.json"))
    update_pointer(pointer, write_object(settings, root / "quota", evidence))
    return evidence


def prepare(db, reader, ref, plan):
    if not initialize_ledger(db, ref):
        return
    with duckdb.connect() as con:
        groups = con.execute("""select channel,day,list(code order by code) from read_parquet(?)
            group by channel,day order by day""", [str(reader.file(plan["data"]))]).fetchall()
    queues = defaultdict(list)
    for channel, day, codes in groups:
        batch = 160 if channel == HF else BATCH
        queues[channel].extend((channel,day,codes[i:i+batch]) for i in range(0,len(codes),batch))
    with db:
        for batches in zip_longest(*(queues[ch] for ch in (BASIC,DS,HF))):
            for packet in batches:
                if packet:
                    enqueue(db, 0, *packet)
        db.execute("insert into boundary values(?)",(ref["sha256"],))


def collect(settings, workers=4):
    root = folder(settings)
    root.mkdir(parents=True,exist_ok=True)
    reader = PublicationReader(settings)
    with exclusive_file_lock(root / "capture.lock"):
        ref, plan = freeze(settings, reader)
        progress = root / "progress.json"
        if progress.exists():
            previous = load_pointer(progress)
            if previous["phase"] == "captured" and previous["plan"] == ref:
                return previous
        if datetime.now(CHINA).strftime("%Y-%m") != "2026-12":
            raise ValueError("this_frozen_quota_is_for_december_2026")
        quota = check_quota(settings, reader, ref, plan)
        with closing(sqlite3.connect(root / "capture.sqlite")) as db:
            prepare(db, reader, ref, plan)
            with db:
                db.execute("update packets set state='todo' where state='running'")
            return run_queue(settings, db, ref, plan, quota, workers, root=root, phases=(0,))
