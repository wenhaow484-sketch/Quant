"""Replay the five-year iFinD volume review into versioned, independently auditable daily partitions."""
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3

import duckdb
import pandas as pd

from .auction_free_review import HF, decode, folder, freeze
from .auction_free_readback import verify_rows
from .auction_history_publish import verify_catalog
from .auction_history_sources import load_pointer
from .auction_named_review import REVIEW_SCHEMA, eligible, review_folder
from .auction_reconciled import VALID
from .bulk_month import fingerprint
from .lake import sha256
from .locking import exclusive_file_lock
from .market_factor_store import update_pointer, write_object
from .minute_source import day_reference
from .opening_auction import CENT, KIND, number, observation, read_auction, register_partitions, releases
from .opening_auction import stage_partition
from .published_experiments import PublicationReader


SCHEMA = dict(REVIEW_SCHEMA, free_review_outcome="VARCHAR", free_review_raw_sha256="VARCHAR",
              free_review_channel="VARCHAR", free_reported_volume_shares="BIGINT")
ACCEPTED = {"zero","positive_agrees","positive_revised"}


def apply(row, daily, channel, ref, received, kind, shares):
    if not eligible(row):
        raise ValueError("free_review_outside_small_volume_scope")
    label = apply_volume(row, daily, channel, ref, received, kind, shares)
    row.update(free_review_outcome=label,free_review_raw_sha256=ref["sha256"],free_review_channel=channel,
               free_reported_volume_shares=shares)
    return label


def apply_volume(row, daily, channel, ref, received, kind, shares):
    """Accept dedicated volume under the common identity, opening-price and turnover checks."""
    if (row["auction_volume_shares"] is not None or row["auction_amount_cny"] is not None
            or row["stock_code"] != daily.stock_code):
        raise ValueError("free_review_would_replace_another_or_previously_accepted_stock")
    label = kind
    if shares is not None:
        if shares<0 or kind!=("zero" if shares==0 else "positive"):
            raise ValueError("inconsistent_free_volume")
        opening = number(daily.open)
        if shares==0:
            amount=0
        elif opening is not None and opening>0 and opening == opening.quantize(CENT):
            amount=shares*opening
        else:
            amount=None
        price,qty,cash,_,status = observation(daily,(shares,amount))
        if row["status"] == "screen_volume_conflict":
            label="dedicated_conflict"
        elif status not in VALID or (row["security_id"] is None or row["security_id"]!=daily.security_id):
            label="daily_or_identity_unverified"
        else:
            label = "zero" if qty==0 else ("positive_agrees" if qty==number(row["screen_volume_as_reported"])
                                           else "positive_revised")
            row.update(auction_price=price,auction_volume_shares=qty,auction_amount_cny=cash,status=status,
                       price_basis="unadjusted_daily_open" if qty else None,
                       amount_basis="shares_times_unadjusted_open" if qty else "zero_from_reported_volume",
                       raw_sha256=ref["sha256"],source_channel=channel,received_at=received,provider_available_at=None,
                       confirmation_sha256=None)
    return label


def seal(settings,root,ref,plan,reader):
    progress=load_pointer(root/"progress.json")
    if progress["phase"]!="captured" or progress["plan"]!=ref or progress["checked"]!=plan["target"]:
        raise ValueError("free_volume_capture_incomplete")
    by_day=defaultdict(list)
    billed=Counter()
    db_uri=(root/"capture.sqlite").as_uri()+"?mode=ro"
    with closing(sqlite3.connect(db_uri,uri=True)) as db:
        db.execute("begin")
        if db.execute("select plan from boundary").fetchone()!=(ref["sha256"],):
            raise ValueError("free_volume_ledger_and_plan_differ")
        for phase,ch,day,codes,raw,n,usage,counts,state in db.execute(
                "select phase,channel,day,codes,ref,n,billed,counts,state from packets order by phase,id"):
            if state=="quota" and phase>0:
                continue
            if state!="ok":
                raise ValueError("unsettled_free_volume_request")
            members=codes.split(",")
            if len(set(members))!=n or len(members)!=n:
                raise ValueError("duplicate_or_missing_request_members")
            batch=json.loads(raw)
            if batch["path"]!=f"raw/ifind_volume_review/{KIND}/{ch}/{day}/{batch['sha256']}.json":
                raise ValueError("free_volume_receipt_path_mismatch")
            by_day[day].append(dict(phase=phase,channel=ch,codes=members,ref=batch,billed=usage,
                                    counts=json.loads(counts)))
            billed[ch]+=usage
    days={}
    data=str(reader.file(plan["data"]))
    with duckdb.connect() as con:
        targets=con.execute("select day,list(code order by code) from read_parquet(?) group by day order by day",[data])
        for day,members in targets.fetchall():
            packets=by_day.pop(day)
            original=[c for p in packets if p["phase"]==0 for c in p["codes"]]
            if sorted(original)!=members:
                raise ValueError("free_volume_requests_do_not_match_target "+day)
            days[day]=write_object(settings,root/"batches",dict(day=day,packets=packets,members=len(members)))
    if by_day or len(days)!=plan["days"] or dict(billed)!=progress["billed"]:
        raise ValueError("free_volume_daily_coverage_or_billing_mismatch")
    data=dict(plan=ref,pilot=load_pointer(root/"pilot.json"),days=days,checked=progress["checked"],
              billed=dict(billed),zero=progress["zero"],positive=progress["positive"],unresolved=progress["unresolved"])
    return write_object(settings,root/"captures",data),data


def replay(reader,day,batch):
    picked={}
    for packet in batch["packets"]:
        ref=packet["ref"]
        raw=reader.json(ref)
        channel=packet["channel"]
        if raw["endpoint"]!=channel or raw["response"]["dataVol"]!=packet["billed"]:
            raise ValueError("free_review_raw_usage_or_source_mismatch")
        answers=decode(raw,day,packet["codes"])
        if Counter(k for k,n in answers.values())!=packet["counts"]:
            raise ValueError("free_review_raw_and_ledger_differ")
        for code,(kind,shares) in answers.items():
            prior=picked.get(code)
            if packet["phase"]==0:
                if prior is not None:
                    raise ValueError("duplicate_primary_free_volume")
            elif (prior is None or prior[-1] is not None or prior[0]==channel or
                  (packet["phase"]==2 and channel!=HF)):
                raise ValueError("unjustified_secondary_free_volume")
            picked[code]=(channel,ref,raw["received_at"],kind,shares)
    if len(picked)!=batch["members"]:
        raise ValueError("free_review_raw_distinct_count_mismatch")
    return picked


def stage(args, *, screen_sample=False):
    settings,day,prior_ref,batch_ref,contract_ref,staged=args
    reader=PublicationReader(settings)
    prior=reader.json(prior_ref)
    batch=reader.json(batch_ref)
    if prior["trade_date"]!=day or batch["day"]!=day:
        raise ValueError("free_review_day_mismatch")
    checkpoint=staged/(day+".json")
    batch_field = "screen_sample_batches" if screen_sample else "free_volume_batches"
    if checkpoint.is_file():
        stored=load_pointer(checkpoint)
        manifest=reader.json(stored["ref"])
        if (manifest["previous"],manifest["publication_contract"],manifest[batch_field])!=(prior_ref,contract_ref,batch_ref):
            raise ValueError("free_review_staged_inputs_moved")
        reader.file(manifest["data"])
        return stored
    picked=replay(reader,day,batch)
    rows={x["stock_code"]:x for x in read_auction(settings,prior_ref,None,6000)}
    daily={r.stock_code:r for r in day_reference(settings,day,prior["daily_source"]).itertuples(index=False)}
    if rows.keys()!=daily.keys() or len(rows)!=prior["expected"] or not picked.keys()<=rows.keys():
        raise ValueError("free_review_wrong_daily_roster")
    counts=Counter()
    numeric=Counter()
    for code,reply in picked.items():
        if screen_sample:
            if rows[code]["status"] != "screen_only_unconfirmed" or daily[code].is_suspended:
                raise ValueError("unexpected_screen_sample_member")
            outcome = apply_volume(rows[code],daily[code],*reply)
        else:
            outcome = apply(rows[code],daily[code],*reply)
        counts[outcome]+=1
        numeric[reply[-2]]+=1
    version=fingerprint(dict(day=day,prior=prior_ref,batch=batch_ref,contract=contract_ref))
    frame=pd.DataFrame(list(rows.values()),columns=list(SCHEMA),dtype=object)
    frame["version"]=version
    for field in ("auction_volume_shares","free_reported_volume_shares"):
        frame[field]=pd.array(frame[field],dtype="Int64")
    for field in ("auction_price","auction_amount_cny"):
        frame[field]=frame[field].map(lambda v: None if pd.isna(v) else str(v))
    old_usable=sum(prior["coverage"].get(k,0) for k in VALID)
    if int(frame.status.isin(VALID).sum())!=old_usable+sum(counts[k] for k in ACCEPTED):
        raise ValueError("free_review_new_usable_count_mismatch")
    refs={r["sha256"]:r for r in prior["raw"]}
    refs.update({p["ref"]["sha256"]:p["ref"] for p in batch["packets"]})
    new,_=stage_partition(settings,day,prior["daily_source"],[refs[k] for k in sorted(refs)],version,frame,
                          SCHEMA,set(rows),publication_contract=contract_ref,previous=prior_ref,
                          inherited_original=prior["inherited_original"],raw_numeric_pairs=prior["raw_numeric_pairs"],
                          preserved_usable=old_usable, **{batch_field:batch_ref,
                              "screen_sample_counts" if screen_sample else "free_review_counts":dict(counts)})
    result=dict(day=day,ref=new,counts=dict(counts),numeric=dict(numeric))
    update_pointer(checkpoint,result)
    return result


def publish(settings,workers=3):
    root=folder(settings)
    with exclusive_file_lock(root/"publish.lock"):
        accepted=root/"acceptance_latest.json"
        if accepted.is_file():
            reader=PublicationReader(settings)
            summary=reader.json(load_pointer(accepted))
            if summary["plan"]!=load_pointer(root/"plan.json"):
                raise ValueError("free_review_acceptance_plan_mismatch")
            from .auction_gap_review import active_after_gap_review
            selected = active_after_gap_review(settings, summary["acceptance"])
            if selected != summary["acceptance"]:
                child = reader.json(selected)
                current = releases(settings)
                archived = reader.json(load_pointer(root / "readback_latest.json"))
                if (archived["acceptance"] != summary["acceptance"] or
                        any(current[d]["ref"] != ref for d, ref in child["manifests"].items())):
                    raise ValueError("free_review_and_active_gap_catalog_disagree")
                return dict(summary, active_acceptance=selected, active_usable=child["usable"])
        else:
            summary=publish_locked(settings,root,workers)
        verify_rows(settings,summary)
        return summary


def publish_locked(settings,root,workers):
    reader=PublicationReader(settings)
    ref,plan=freeze(settings)
    parent=reader.json(plan["parent"])
    captured_ref,captured=seal(settings,root,ref,plan,reader)
    files=("auction_free_review","auction_free_publish","opening_auction","minute_source")
    contract=dict(parent=plan["parent"],plan=ref,capture=captured_ref,method="dedicated_opening_volume_and_unadjusted_open_v1",
                  code={f:sha256(Path(__file__).with_name(f+".py")) for f in files})
    contract_ref=write_object(settings,root/"contracts",contract)
    staged=root/"staged"/contract_ref["sha256"][:20]
    staged.mkdir(parents=True,exist_ok=True)
    original=parent["manifests"]
    opened=dict(original)
    expected=Counter(parent["statuses"])
    totals,numeric=Counter(),Counter()
    inputs=[(settings,d,original[d],b,contract_ref,staged) for d,b in sorted(captured["days"].items())]
    entries=[]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for i,entry in enumerate(pool.map(stage,inputs,chunksize=2),1):
            day=entry["day"]
            manifest=reader.json(entry["ref"])
            old=reader.json(original[day])
            opened[day]=entry["ref"]
            expected.subtract(old["coverage"])
            expected.update(manifest["coverage"])
            totals.update(entry["counts"])
            numeric.update(entry["numeric"])
            entries.append((entry["ref"],{k:manifest[k] for k in ("trade_date","version","expected","coverage","data")},old["version"]))
            if i%100==0 or i==len(inputs):
                print("verified auction partitions",i,"/",len(inputs),flush=True)
    if (sum(totals.values())!=captured["checked"] or numeric["zero"]!=captured["zero"] or
            numeric["positive"]!=captured["positive"] or sum(numeric.values())!=captured["checked"]):
        raise ValueError("free_review_replay_totals_differ_from_collector")
    new_zero=totals["zero"]
    new_positive=totals["positive_agrees"]+totals["positive_revised"]
    if (parent["statuses"].get("no_trade",0)+new_zero!=expected["no_trade"] or
            parent["statuses"].get("traded",0)+new_positive!=expected["traded"]):
        raise ValueError("free_review_source_and_formal_status_totals_differ")
    base=review_folder(settings).parent
    with exclusive_file_lock(settings.state/(KIND+".publish.lock"),timeout=45):
        active=releases(settings)
        if any(active[d]["ref"] not in (original[d],opened[d]) for d in original):
            raise ValueError("free_review_parent_moved")
        register_partitions(settings,entries)
        quota_keys={"total":{"target":parent["expected"],"with_both":parent["raw_numeric"]}}
        acceptance=verify_catalog(settings,original,opened,contract_ref,quota_keys,base,expected_statuses=expected)
        result=dict(parent=plan["parent"],capture=captured_ref,plan=ref,acceptance=acceptance["ref"],
                    target=plan["target"],changed_days=len(entries),counts=dict(totals),raw_counts=dict(numeric),
                    new_zero=new_zero,new_positive=new_positive,usable=acceptance["usable"],expected=acceptance["expected"],
                    billed=captured["billed"])
        update_pointer(root/"acceptance_latest.json",write_object(settings,root/"acceptance",result))
    return result
