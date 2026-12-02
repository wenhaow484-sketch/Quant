"""Replay enterprise volume-only bulk receipts into immutable opening-auction releases."""
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3

import duckdb
import pandas as pd

from .auction_free_publish import ACCEPTED, SCHEMA, apply_volume
from .auction_gap_publish import validate_candidate
from .auction_history_publish import verify_catalog
from .auction_history_sources import load_pointer
from .auction_named_review import review_folder
from .auction_reconciled import VALID
from .bulk_month import fingerprint
from .ifind_mcp_auction_rows import VOL, volume_only_rows
from .lake import sha256
from .locking import exclusive_file_lock
from .market_factor_store import update_pointer, write_object
from .market_month import file_reference
from .minute_quality import immutable_parquet
from .minute_source import day_reference
from .opening_auction import KIND, base_catalog, read_auction, register_partitions, releases, stage_partition
from .published_experiments import PublicationReader


def folder(settings):
    return settings.reports / KIND / "jobs" / "enterprise_pending_volume_20261201"


def active_child(settings, parent):
    pointer=folder(settings)/"acceptance_latest.json"
    if not pointer.exists():
        return parent
    result=PublicationReader(settings).json(load_pointer(pointer))
    if result["base"]!=parent:
        raise ValueError("enterprise_volume_parent_disagrees")
    return result["acceptance"]


def read_snapshot(settings, reader, root, plan, previously_done, minimum):
    path=root/"capture.sqlite"
    by_day=defaultdict(dict)
    sources={}
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=30)) as db:
        db.row_factory=sqlite3.Row
        db.execute("begin")
        if db.execute("select value from meta where key='parent'").fetchone()[0]!=plan["parent"]["sha256"]:
            raise ValueError("enterprise_volume_wrong_roster")
        mode=db.execute("select value from meta where key='dispatch_mode'").fetchone()
        allow_inline=bool(mode and mode[0]=="named_gaps")
        have_stocks=db.execute("select 1 from sqlite_master where type='table' and name='stock_exports'").fetchone()
        cutoff=None
        settled="rpc is not null" if allow_inline else "csv is not null"
        export_ids=f"""select id as packet from packets where {settled}
                     union all select -id from repairs where {settled}"""
        named_min=None
        if have_stocks:
            cutoff=int(db.execute("select value from meta where key='packet_cutover_max_id'").fetchone()[0])
            export_ids+=" union all select id from stock_exports where csv is not null and state in ('exported','partial_csv')"
        if allow_inline:
            named_min=db.execute("select min(id) from named_packets").fetchone()[0]
            export_ids+=" union all select id from named_packets where state in ('complete','partial') and rpc is not null"
        numeric=dict(db.execute("with exports as ("+export_ids+""")
                   select r.packet,count(*) from receipts r join exports x using(packet)
                   where r.kind='number' group by r.packet"""))
        selected=sorted(numeric.keys()-previously_done)
        if not selected or sum(numeric[i] for i in selected)<minimum:
            return None
        for i in selected:
            table="packets" if i>0 else "repairs"
            if cutoff is not None and i>cutoff:
                table="stock_exports"
            if named_min is not None and i>=named_min:
                table="named_packets"
            p=db.execute(f"select * from {table} where id=?",(abs(i),)).fetchone()
            if not p or p["state"] in ("sent","queued") or not p["rpc"]:
                raise ValueError("enterprise_volume_unsettled_capture")
            rpc=json.loads(p["rpc"])
            csv=json.loads(p["csv"]) if p["csv"] else None
            raw=reader.json(rpc)
            codes=json.loads(p["codes"])
            if (raw["endpoint"]!="get_stock_performance" or raw["provider"]!="ifind_stock_mcp" or
                raw["requested_day"]!=p["lo"] or VOL not in raw["query"] or "成交额" in raw["query"] or
                re.findall(r"[0-9]{6}\.(?:SH|SZ)",raw["query"])!=codes or
                re.findall(r"\d{4}-\d{2}-\d{2}",raw["query"])!=
                    ([p["lo"]] if table=="named_packets" else [p["lo"],p["hi"]])):
                raise ValueError("enterprise_receipt_request_mismatch")
            saved=reader.json(csv) if csv else None
            if saved and saved["parent"]!=rpc:
                raise ValueError("enterprise_csv_request_mismatch")
            replay=volume_only_rows(raw,saved)
            origin=csv or rpc
            channel="stock_mcp_csv" if csv else "stock_mcp_interval_preview"
            if table=="named_packets":
                channel="stock_mcp_named"
            sources[i]=dict(raw=rpc,source=origin,received=raw["received_at"],channel=channel)
            for day,code,shares in db.execute("select day,code,shares from receipts where packet=? and kind='number'",(i,)):
                if (not p["lo"]<=day<=p["hi"] or code not in codes or replay.get((day,code))!=shares
                        or shares is None or code in by_day[day]):
                    raise ValueError("enterprise_shares_differ_from_immutable_receipt")
                by_day[day][code]=(i,shares)
    keys=pd.DataFrame([(d,c) for d,rows in by_day.items() for c in rows],columns=["day","code"])
    with duckdb.connect() as db:
        db.register("picked",keys)
        absent=db.execute("select count(*) from picked anti join read_parquet(?) using(day,code)",
                          [str(reader.file(plan["roster"]))]).fetchone()[0]
    if absent or len(keys)!=sum(numeric[i] for i in selected):
        raise ValueError("enterprise_replay_outside_frozen_roster")
    return selected,by_day,sources


def stage_day(args):
    settings,day,prev_ref,batch_ref,contract_ref=args
    reader=PublicationReader(settings)
    prior=reader.json(prev_ref)
    batch=reader.json(batch_ref)
    rows={x["stock_code"]:x for x in read_auction(settings,prev_ref,None,6000)}
    market={x.stock_code:x for x in day_reference(settings,day,prior["daily_source"]).itertuples(index=False)}
    if rows.keys()!=market.keys() or len(rows)!=prior["expected"] or batch["day"]!=day or prior["trade_date"]!=day:
        raise ValueError("enterprise_replay_daily_roster_changed")
    sources=batch["sources"]
    counts=Counter()
    wanted=[]
    raw={ref["sha256"]:ref for ref in prior["raw"]}
    for code,(packet,shares) in batch["rows"].items():
        source=sources[str(packet)]
        ref=source["source"]
        raw[ref["sha256"]]=ref
        row=rows[code]
        if market[code].is_suspended:
            raise ValueError("unexpected_suspended_auction_target")
        status=apply_volume(row,market[code],source["channel"],ref,source["received"],"positive" if shares else "zero",shares)
        counts[status]+=1
        if status in ACCEPTED:
            wanted.append((day,code,shares,str(row["auction_amount_cny"]),row["amount_basis"],row["raw_sha256"],row["source_channel"]))
    if not wanted:
        return day,prev_ref,dict(counts),[]
    if set(next(iter(rows.values())))-set(SCHEMA):
        raise ValueError("unknown_prior_auction_columns")
    version=fingerprint(dict(previous=prev_ref,batch=batch_ref,contract=contract_ref,day=day))
    frame=pd.DataFrame(list(rows.values()),columns=list(SCHEMA),dtype=object)
    frame["version"]=version
    for field in ("auction_volume_shares","free_reported_volume_shares"):
        frame[field]=pd.array(frame[field],dtype="Int64")
    for field in ("auction_price","auction_amount_cny"):
        frame[field]=frame[field].map(lambda v: None if pd.isna(v) else str(v))
    usable=sum(prior["coverage"].get(k,0) for k in VALID)
    if int(frame.status.isin(VALID).sum())!=usable+len(wanted):
        raise ValueError("enterprise_stage_count_mismatch")
    new,_=stage_partition(settings,day,prior["daily_source"],[raw[k] for k in sorted(raw)],version,frame,SCHEMA,set(rows),
                    previous=prev_ref,publication_contract=contract_ref,enterprise_volume_batch=batch_ref,
                    inherited_original=prior["inherited_original"],raw_numeric_pairs=prior["raw_numeric_pairs"],
                    preserved_usable=usable,enterprise_outcomes=dict(counts))
    return day,new,dict(counts),wanted


def verify_quantities(db, table, path):
    n,bad=db.execute(f"""select count(*),countif(a.stock_code is null or a.auction_volume_shares is distinct from w.shares
                  or a.auction_amount_cny is distinct from cast(w.cny as decimal(24,2))
                  or a.amount_basis is distinct from w.basis or a.raw_sha256 is distinct from w.sha
                  or a.source_channel is distinct from w.channel)
                  from read_parquet(?) w left join {table} a on a.stock_code=w.code and a.trade_date=w.day::date""",[str(path)]).fetchone()
    if bad:
        raise ValueError("enterprise_quantity_or_provenance_mismatch")
    return n


def commit_ready(settings,root,reader,ready_ref):
    ready=reader.json(ready_ref)
    base=review_folder(settings).parent
    old=reader.json(ready["parent"])
    originals=old["manifests"]
    opened=dict(originals,**ready["changed"])
    wanted=reader.file(ready["expected_rows"])
    with exclusive_file_lock(root/"register.lock",timeout=180), exclusive_file_lock(settings.state/(KIND+".publish.lock"),timeout=120):
        live=load_pointer(base/"published_latest.json")["ref"]
        already_selected=live!=ready["parent"]
        if already_selected:
            checked=reader.json(live)
            if checked["manifests"]!=opened or checked["publication_contract"]!=ready["contract"]:
                raise ValueError("enterprise_publication_unrelated_parent")
        entries=[]
        for d,r in ready["changed"].items():
            m=reader.json(r)
            entries.append((r,{k:m[k] for k in ("trade_date","version","expected","coverage","data")},reader.json(originals[d])["version"]))
        active=releases(settings)
        if any(active[d]["ref"] not in (originals[d],opened[d]) for d in originals):
            raise ValueError("enterprise_live_partition_moved")
        if not already_selected:
            register_partitions(settings,entries)
        with base_catalog(settings) as db:
            db.execute("set threads=3")
            if verify_quantities(db,"auction_base_daily",wanted)!=ready["added"]:
                raise ValueError("enterprise_live_readback_wrong_count")
        if not already_selected:
            totals={"total":{"target":old["expected"],"with_both":old["raw_numeric"]}}
            checked=verify_catalog(settings,originals,opened,ready["contract"],totals,base,expected_statuses=ready["statuses"])
            live=checked["ref"]
        result=dict(base=ready["base"],parent=ready["parent"],acceptance=live,plan=ready["plan"],wave=ready_ref,
                    added=ready["added"],cumulative=ready["cumulative"],packets=ready["packets"],
                    counts=ready["counts"],usable=checked["usable"],expected=checked["expected"])
        update_pointer(root/"acceptance_latest.json",write_object(settings,root/"acceptances",result))
        return result


def publish(settings,workers=3,minimum=1):
    root=folder(settings)
    reader=PublicationReader(settings)
    with exclusive_file_lock(root/"publisher.lock"):
        task_ref=load_pointer(root/"plan.json")
        plan=reader.json(task_ref)
        latest=root/"acceptance_latest.json"
        prior=reader.json(load_pointer(latest)) if latest.exists() else {}
        prepared=root/"registration.json"
        if prepared.exists() and load_pointer(prepared)!=prior.get("wave"):
            prior=commit_ready(settings,root,reader,load_pointer(prepared))
        parent=prior.get("acceptance",plan["parent"])
        if (prior and (prior["base"]!=plan["parent"] or prior["plan"]!=task_ref)) or load_pointer(review_folder(settings).parent/"published_latest.json")["ref"]!=parent:
            raise ValueError("enterprise_publish_expected_parent_unavailable")
        done=set(prior.get("packets",[]))
        received=read_snapshot(settings,reader,root,plan,done,minimum)
        if received is None:
            return dict(added=0,cumulative=prior.get("cumulative",0))
        added_packets,by_day,source=received
        old=reader.json(parent)
        originals=old["manifests"]
        batches={}
        for day,values in sorted(by_day.items()):
            ids={x[0] for x in values.values()}
            batches[day]=write_object(settings,root/"publication_batches"/day,dict(day=day,rows=values,
                                             sources={str(i):source[i] for i in sorted(ids)}))
        contract=write_object(settings,root/"contracts",dict(parent=parent,plan=task_ref,batches=batches,
              method="dedicated_volume_times_unadjusted_open_v1",code={f:sha256(Path(__file__).with_name(f+".py")) for f in
                    ("auction_enterprise_publish","ifind_mcp_auction_rows","auction_free_publish","opening_auction")}))
        jobs=[(settings,d,originals[d],batches[d],contract) for d in sorted(batches)]
        changed={}
        wanted=[]
        counts=Counter()
        statuses=Counter(old["statuses"])
        with ProcessPoolExecutor(max_workers=workers) as pool:
            for day,new,labels,items in pool.map(stage_day,jobs,chunksize=2):
                counts.update(labels)
                wanted.extend(items)
                if items:
                    changed[day]=new
                    statuses.subtract(reader.json(originals[day])["coverage"])
                    statuses.update(reader.json(new)["coverage"])
        if len(wanted)!=sum(counts[k] for k in ACCEPTED) or sum(counts.values())!=sum(map(len,by_day.values())):
            raise ValueError("enterprise_candidate_counts_disagree")
        if not changed:
            raise ValueError("no_enterprise_values_passed_daily_validation")
        selected=dict(originals,**changed)
        validate_candidate(settings,originals,selected,{d:by_day[d] for d in changed})
        fields=["day","code","shares","cny","basis","sha","channel"]
        with duckdb.connect() as db:
            db.execute("set threads=3")
            db.register("expected_values",pd.DataFrame(wanted,columns=fields))
            path=immutable_parquet(db,"select * from expected_values order by day,code",root/"expected.parquet")
            db.read_parquet([str(reader.file(reader.json(x)["data"])) for x in changed.values()],
                             union_by_name=True,hive_partitioning=False).create_view("staged")
            if verify_quantities(db,"staged",path)!=len(wanted):
                raise ValueError("enterprise_candidate_readback_wrong_count")
        ready=dict(base=plan["parent"],plan=task_ref,parent=parent,contract=contract,changed=changed,counts=dict(counts),
                   statuses=dict(statuses),added=len(wanted),cumulative=prior.get("cumulative",0)+len(wanted),
                   packets=sorted(done.union(added_packets)),expected_rows=file_reference(settings,path))
        ref=write_object(settings,root/"registrations",ready)
        update_pointer(prepared,ref)
        return commit_ready(settings,root,reader,ref)
