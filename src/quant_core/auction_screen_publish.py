"""Publish the sampled screener review and measure agreement against dated source receipts."""
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from math import sqrt
from pathlib import Path

import duckdb
import pandas as pd

from .auction_free_publish import ACCEPTED, replay, seal, stage
from .auction_gap_publish import validate_candidate
from .auction_history_publish import verify_catalog
from .auction_history_sources import load_pointer
from .auction_named_review import review_folder
from .auction_screen_review import folder
from .lake import quote, sha256
from .locking import exclusive_file_lock
from .market_factor_store import update_pointer, write_object
from .market_month import file_reference
from .minute_quality import immutable_parquet
from .opening_auction import KIND, base_catalog, register_partitions, releases
from .published_experiments import PublicationReader


def receipt_table(settings, reader, root, plan, captured):
    records, by_day = [], {}
    for day, ref in sorted(captured["days"].items()):
        observed = replay(reader, day, reader.json(ref))
        by_day[day] = list(observed)
        for code, (channel, raw, _, kind, shares) in observed.items():
            records.append((day, code, channel, raw["sha256"], kind, shares))
    evidence = pd.DataFrame(records, columns=["day","code","channel","digest","kind","shares"])
    evidence["shares"] = pd.array(evidence["shares"], dtype="Int64")
    with duckdb.connect() as db:
        db.register("evidence", evidence)
        roster = quote(reader.file(plan["data"]))
        sql = f"""select r.*, e.digest,e.kind,e.shares from read_parquet({roster}) r
            join evidence e using(day,code,channel) order by r.day,r.code"""
        n, uniq, nonempty = db.execute(f"""select count(*),count(distinct (day,code)),count(shares)
                                           from ({sql})""").fetchone()
        if n != plan["target"] or n != len(records) or uniq != n or nonempty != n-captured["unresolved"]:
            raise ValueError("screen_sample_raw_keys_or_reported_volume_missing")
        path = immutable_parquet(db, sql, root / "observations.parquet")
    return file_reference(settings, path), by_day


def agreement(db, receipts, auction_table, target, added):
    """Use exactly the frozen keys. Exclude missing/unvalidated reference values from accuracy."""
    db.execute(f"""create or replace temp table score_rows as
        select r.*, a.status,a.auction_volume_shares as formal_shares,a.auction_amount_cny as cash,
          try_cast(a.screen_amount_as_reported as decimal(25,4)) as smart_cash,
          a.status in ('traded','no_trade') as accepted,
          (a.stock_code is null or a.screen_raw_sha256 is null
            or try_cast(a.screen_volume_as_reported as decimal(25,4)) is distinct from r.shown
            or case when a.status in ('traded','no_trade') then
              (r.shares is null or a.raw_sha256 is distinct from r.digest
               or a.source_channel is distinct from r.channel
               or a.auction_volume_shares is distinct from r.shares
               or (a.status='traded' and (r.shares<=0 or a.auction_price is null
                 or a.amount_basis is distinct from 'shares_times_unadjusted_open'
                 or a.auction_amount_cny is distinct from r.shares*a.auction_price))
               or (a.status='no_trade' and (r.shares!=0 or a.auction_price is not null
                 or a.auction_amount_cny is distinct from 0 or a.amount_basis is distinct from 'zero_from_reported_volume')))
            else (a.status is distinct from 'screen_only_unconfirmed' or a.auction_volume_shares is not null
                    or a.auction_amount_cny is not null) end) as bad
        from read_parquet({quote(receipts)}) r left join {auction_table} a
          on r.day::date=a.trade_date and r.code=a.stock_code""")
    n, uniq, bad, usable = db.execute("""select count(*), count(distinct(day,code)),countif(bad),
                                               countif(accepted) from score_rows""").fetchone()
    if (n, uniq, bad, usable) != (target, target, 0, added):
        raise ValueError(f"screen_review_catalog_and_individual_receipts_disagree: {n,uniq,bad,usable}")
    result = db.execute("""select recent,stratum,channel,count(*) as requested,
        countif(accepted) as compared,countif(shares is null) as source_unknown,
        countif(accepted and (shown>0)=(shares>0)) as same_activity,
        countif(accepted and shown=shares) as same_shares,
        countif(accepted and shown>0 and shares=0) as false_positive,
        countif(accepted and shown=0 and shares>0) as false_negative,
        countif(accepted and shown=0 and shares=0) as both_zero,
        countif(accepted and shown>0 and shares>0) as both_positive,
        countif(accepted and shown>0 and shares>0 and shown=shares) as same_positive_shares,
        countif(accepted and smart_cash is not null) as cash_compared,
        countif(accepted and round(smart_cash,2)=cash) as cash_agrees_to_cent
        from score_rows group by grouping sets ((),(channel),(recent,stratum)) order by 1,2,3""")
    rows = [dict(zip([c[0] for c in result.description], row)) for row in result.fetchall()]
    total, = [r for r in rows if r["recent"] is None and r["channel"] is None]
    if total["both_zero"] + total["both_positive"] + total["false_positive"] + total["false_negative"] != added:
        raise ValueError("unreconciled_screener_confusion_matrix")
    return dict(total=total, sources=[r for r in rows if r["channel"]],
                strata=[r for r in rows if r["recent"] is not None])


def population_estimates(strata, scores):
    """Weight the census and the proportional sample back to their own populations."""
    results = {(r["recent"],r["stratum"]):r for r in scores}
    total = sum(h["population"] for h in strata)
    estimates = {}
    for metric in ("same_activity","same_shares"):
        lower = upper = variance = 0.0
        complete = True
        for h in strata:
            r = results[h["recent"],h["stratum"]]
            n, population = h["sample"], h["population"]
            if not n or r["requested"] != n:
                raise ValueError("reported_sample_strata_changed")
            share, weight = r[metric]/n, population/total
            lower += weight*share
            upper += weight*(r[metric]+n-r["compared"])/n
            complete &= r["compared"] == n
            if n < population:
                if n < 2:
                    complete = False
                else:
                    variance += weight**2*(1-n/population)*share*(1-share)/(n-1)
        estimates[metric] = dict(assuming_unknown_disagree=lower, assuming_unknown_agree=upper)
        if complete:
            margin = 1.96*sqrt(variance)
            estimates[metric].update(estimate=lower,approx_95=[max(0,lower-margin),min(1,lower+margin)])
    return estimates


def publish(settings, workers):
    root = folder(settings)
    reader = PublicationReader(settings)
    base = review_folder(settings).parent
    with exclusive_file_lock(root / "publish.lock"):
        accepted = root / "acceptance_latest.json"
        if accepted.is_file():
            report = reader.json(load_pointer(accepted))
            from .auction_enterprise_publish import active_child as enterprise_child
            selected = enterprise_child(settings, report["acceptance"])
            if (load_pointer(base/"published_latest.json")["ref"] != selected or
                    load_pointer(root/"plan.json") != report["plan"]):
                raise ValueError("screen_sample_acceptance_moved")
            return report if selected == report["acceptance"] else dict(report, active_acceptance=selected)
        plan_ref = load_pointer(root/"plan.json")
        plan = reader.json(plan_ref)
        captured_ref, captured = seal(settings, root, plan_ref, plan, reader)
        observed_ref, by_day = receipt_table(settings, reader, root, plan, captured)
        observed_path = reader.file(observed_ref)
        contract = dict(parent=plan["parent"], plan=plan_ref, capture=captured_ref, observations=observed_ref,
                        method="stratified_screener_sample_dedicated_volume_v1",
                        code={k:sha256(Path(__file__).with_name(k+".py")) for k in
                              ("auction_screen_review","auction_screen_publish","auction_free_publish",
                               "auction_free_review","opening_auction")})
        contract_ref = write_object(settings, root/"contracts", contract)
        staged = root/"stage"/contract_ref["sha256"][:16]
        staged.mkdir(parents=True,exist_ok=True)
        parent = reader.json(plan["parent"])
        original = parent["manifests"]
        opened = dict(original)
        expected, counts = Counter(parent["statuses"]), Counter()
        jobs = [(settings,d,original[d],b,contract_ref,staged) for d,b in sorted(captured["days"].items())]
        entries = []
        with ProcessPoolExecutor(max_workers=workers) as pool:
            for i,entry in enumerate(pool.map(partial(stage,screen_sample=True),jobs,chunksize=3),1):
                day = entry["day"]
                old, new = reader.json(original[day]), reader.json(entry["ref"])
                opened[day] = entry["ref"]
                counts.update(entry["counts"])
                expected.subtract(old["coverage"])
                expected.update(new["coverage"])
                entries.append((entry["ref"],{k:new[k] for k in ("trade_date","version","expected","coverage","data")},
                                old["version"]))
                if i%100 == 0 or i == len(jobs):
                    print("staged",i,"/",len(jobs),flush=True)
        added = sum(counts[k] for k in ACCEPTED)
        if (sum(counts.values()) != plan["target"] or
                expected["traded"] + expected["no_trade"] != parent["usable"] + added):
            raise ValueError("screen_review_updated_coverage_disagrees")
        checked_rows = validate_candidate(settings, original, opened, by_day)
        with duckdb.connect() as db:
            db.execute("set threads=4")
            db.read_parquet([str(reader.file(x[1]["data"])) for x in entries],
                            union_by_name=True, hive_partitioning=False).create_view("staged_auction")
            predicted = agreement(db, observed_path, "staged_auction", plan["target"], added)
        weighted = population_estimates(plan["strata"],predicted["strata"])
        with exclusive_file_lock(settings.state/(KIND+".publish.lock"),timeout=45):
            active = releases(settings)
            if any(active[d]["ref"] not in (original[d],opened[d]) for d in original):
                raise ValueError("screen_sample_parent_changed")
            register_partitions(settings, entries)
            with base_catalog(settings) as db:
                db.execute("set threads=4")
                confirmed = agreement(db, observed_path, "auction_base_daily", plan["target"], added)
            if predicted != confirmed:
                raise ValueError("screen_sample_live_and_staged_agreement_differ")
            summary = verify_catalog(settings,original,opened,contract_ref,
                {"total":{"target":parent["expected"],"with_both":parent["raw_numeric"]}}, base,
                expected_statuses=expected)
            result = dict(parent=plan["parent"], plan=plan_ref, capture=captured_ref, observations=observed_ref,
                          acceptance=summary["ref"], target=plan["target"], population=plan["population"],
                          added=added, pending=plan["target"]-added, counts=dict(counts), days=len(entries),
                          compared_partition_rows=checked_rows, billed=captured["billed"], agreement=confirmed,
                          weighted=weighted,
                          usable=summary["usable"], expected=summary["expected"])
            update_pointer(accepted, write_object(settings,root/"acceptance",result))
        return result
