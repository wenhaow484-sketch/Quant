"""Stage, select and verify daily auction partitions from a completed, offline small-query pass."""
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
import json
from pathlib import Path
import pandas as pd

from .auction_history_sources import HistorySources, load_pointer
from .auction_reconciled import DaySelection, PUBLISHED_SCHEMA, VALID
from .bulk_month import fingerprint
from .lake import sha256, utc_now
from .locking import exclusive_file_lock
from .market_factor_store import update_pointer, write_object
from .minute_job import job_folder
from .minute_source import day_reference
from .opening_auction import KIND, base_catalog, read_auction, register_partitions, releases, stage_partition
from .published_experiments import PublicationReader


def inputs(settings):
    reader = PublicationReader(settings)
    jobs = settings.reports / KIND / "jobs"
    archive = jobs / "mcp_20130104_20261127" / "preview"
    independent = jobs / "data_api_independent_20261130"
    root = archive / "recent_publication"
    audit = load_pointer(archive / "raw_first" / "named_pass_latest.json")["ref"]
    report = reader.json(audit)
    if not report["all_missing_keys_addressed"] or report["needs_one_named_attempt"]:
        raise ValueError("named_pass_incomplete")
    extension = reader.json(report["extension_roster"])
    plan_ref = load_pointer(job_folder(settings, "2013-01-01","2026-11-27",512) / "plan.json")
    plan = reader.json(plan_ref)
    targets = {day:plan["sources"][batch] for day,batch in plan["days"].items()
               if report["scope_start"]<=day<=report["scope_end"]}
    targets[extension["day"]] = extension["frozen_daily"]
    if len(targets)!=report["total"]["sessions"]:
        raise ValueError("frozen_session_count_mismatch")
    exact = load_pointer(root / "exact_index_latest.json")["ref"]
    contract = dict(named_pass=audit, daily_plan=plan_ref, exact_audit=exact,
                    precision=load_pointer(archive / "precision_audit.json"),
                    screen_precision=load_pointer(independent / "screen_precision_for_publication.json"),
                    missing_status_audit=load_pointer(archive / "raw_first" / "recent_missing_by_trading_status_latest.json")["ref"],
                    method="dedicated_auction_or_independently_confirmed_shares_times_unadjusted_open_v2")
    for ref in (contract["precision"],contract["screen_precision"],contract["missing_status_audit"]):
        reader.json(ref)
    files=("auction_history_sources","auction_reconciled","auction_preview","auction_exact_audit","opening_auction","auction_history_publish")
    contract["code"]={name:sha256(Path(__file__).with_name(name+".py")) for name in files}
    return archive, independent, root, contract, report, targets


def init_worker(settings, archive, independent, contract, staged):
    global source_store, contract_ref, stage_folder
    source_store = HistorySources(settings,archive,independent,contract["exact_audit"])
    contract_ref = contract["contract_ref"]
    stage_folder = staged


def prepare_day(day, daily_source, prior):
    store = source_store
    s = store.settings
    reader = store.reader
    previous = prior["version"] if prior else None
    checkpoint = stage_folder / (day+".json")
    if checkpoint.is_file():
        stored = load_pointer(checkpoint)
        manifest = reader.json(stored["ref"])
        if (manifest["publication_contract"]!=contract_ref or manifest["daily_source"]!=daily_source
                or manifest["trade_date"]!=day or previous not in {stored["previous"],manifest["version"]}):
            raise ValueError("staged_auction_version_conflict "+day)
        reader.file(manifest["data"])
        return day
    roster = day_reference(s,day,daily_source)
    selected = DaySelection(day,roster)
    inherited=prior and prior["ref"]
    if inherited:
        latest=reader.json(inherited)
        if latest.get("publication_contract"):
            # Re-evaluate previously reconciled sources when the rules change. Only the
            # dedicated original release may serve as independent historical evidence.
            inherited=latest.get("inherited_original",latest["previous"])
    if inherited:
        frame = pd.DataFrame(read_auction(s,inherited,None,6000),dtype=object)
        selected.freeze_prior(inherited,frame)
    fallback = store.fill(selected)
    raw_refs = [selected.refs[h] for h in sorted(selected.refs)]
    version = fingerprint(dict(day=day,daily=daily_source,raw=raw_refs,contract=contract_ref,prior=prior and prior["ref"]))
    frame = selected.frame(version,*(fallback or (None,None)))
    held=set(frame.loc[frame.status.isin(VALID),"stock_code"])
    if not getattr(selected,"prior_usable",set()).issubset(held):
        raise ValueError("validated_existing_auction_would_be_lost "+day)
    valid = frame.status.isin(VALID)
    nums = ["auction_volume_shares","auction_amount_cny"]
    if frame.loc[valid,nums].isna().any().any() or frame.loc[~valid,nums].notna().any().any():
        raise ValueError("auction_missingness_contract_failed "+day)
    ref, _ = stage_partition(s,day,daily_source,raw_refs,version,frame,PUBLISHED_SCHEMA,set(selected.daily),
                             publication_contract=contract_ref,previous=prior and prior["ref"],
                             inherited_original=inherited,
                             raw_numeric_pairs=len(selected.raw_pairs),disagreements=dict(selected.disagreements),
                             preserved_usable=len(getattr(selected,"prior_usable",set())))
    update_pointer(checkpoint,dict(ref=ref,previous=previous))
    return day


def verify_catalog(settings, days, opened, contract, captured, root, *, expected_statuses=None):
    registered = releases(settings)
    if any(registered[d]["ref"]!=ref for d,ref in opened.items()):
        raise ValueError("normal_catalog_not_selecting_staged_reference")
    first, last = min(days), max(days)
    with base_catalog(settings) as db:
        db.execute("set threads=3")
        # Uniqueness of each day is verified by the per-partition disk readback.
        # Check all days again via the ordinary user-facing view after the transaction.
        rows = db.execute("""select trade_date::varchar,status,count(*),count(auction_volume_shares),
                     count(auction_amount_cny),count(distinct stock_code) from auction_base_daily
                     where trade_date between ? and ? group by trade_date,status""",[first,last]).fetchall()
        previous_revisions=db.execute("""select count(*) from information_schema.tables
                          where table_name='auction_partition_history'""").fetchone()[0]
        retained = (db.execute("select count(*) from auction_partition_history where trade_date between ? and ?",
                               [first,last]).fetchone()[0] if previous_revisions else 0)
    totals, day_counts = Counter(), Counter()
    for d,status,n,vs,amt,distinct in rows:
        if distinct!=n or (vs,amt)!=((n,n) if status in VALID else (0,0)):
            raise ValueError("normal_auction_view_readback_failed "+d)
        totals[status]+=n
        day_counts[d]+=n
    if (day_counts.keys()!=set(days) or any(day_counts[d]!=registered[d]["expected"] for d in days)
            or sum(totals.values())!=captured["total"]["target"]):
        raise ValueError("normal_auction_view_scope_mismatch")
    if expected_statuses is not None and totals != Counter(expected_statuses):
        raise ValueError("normal_auction_view_statuses_differ_from_staged_partitions")
    report=dict(first=first,last=last,sessions=len(days),expected=sum(totals.values()),
                statuses=dict(totals),usable=sum(totals[k] for k in VALID),raw_numeric=captured["total"]["with_both"],
                previous_versions_retained=retained,publication_contract=contract,manifests=opened,
                checked=utc_now())
    result=write_object(settings,root/"acceptance",report)
    update_pointer(root/"published_latest.json",dict(ref=result,checked=report["checked"]))
    return {k:v for k,v in report.items() if k not in {"manifests","publication_contract"}} | {"ref":result}


def publish_history(settings, workers=3, *, stage_days=()):
    archive, other, root, basis, passed, days = inputs(settings)
    reviewed_file = root / "zero_review" / "acceptance_latest.json"
    if reviewed_file.is_file() and not stage_days:
        reader = PublicationReader(settings)
        reviewed = reader.json(load_pointer(reviewed_file))
        selected_ref = reviewed["acceptance"]
        from .auction_free_review import folder as free_folder
        free_file = free_folder(settings)/"acceptance_latest.json"
        if free_file.is_file():
            free = reader.json(load_pointer(free_file))
            if free["parent"] != selected_ref:
                raise ValueError("free_review_does_not_extend_named_publication")
            from .auction_gap_review import active_after_gap_review
            selected_ref = active_after_gap_review(settings, free["acceptance"])
        if load_pointer(root / "published_latest.json")["ref"] != selected_ref:
            raise ValueError("named_review_and_active_auction_publications_differ")
        accepted = reader.json(selected_ref)
        parent = reader.json(reviewed["parent"])
        original = reader.json(parent["publication_contract"])
        if any(original[k] != basis[k] for k in basis if k != "code"):
            raise ValueError("new_history_inputs_require_reconciling_the_named_review")
        current = releases(settings)
        if any(current[d]["ref"] != r for d,r in accepted["manifests"].items()):
            raise ValueError("active_catalog_differs_from_accepted_named_review")
        return {k:v for k,v in accepted.items() if k not in {"manifests","publication_contract"}} | {"ref":selected_ref}
    ref = write_object(settings,root/"contracts",basis)
    staged = root/"staged"/ref["sha256"]
    staged.mkdir(parents=True,exist_ok=True)
    registered = releases(settings)
    targets = list(stage_days) or sorted(days, reverse=True)
    args = settings, archive, other, dict(basis,contract_ref=ref), staged
    print("offline partitions",len(targets),"workers",workers,"contract",ref["sha256"][:12],flush=True)
    if workers==1:
        init_worker(*args)
        try:
            for day in targets:
                prepare_day(day,days[day],registered.get(day))
        finally:
            source_store.close()
    else:
        with ProcessPoolExecutor(workers,initializer=init_worker,initargs=args) as pool:
            futures=[pool.submit(prepare_day,d,days[d],registered.get(d)) for d in targets]
            try:
                for n,future in enumerate(as_completed(futures),1):
                    day=future.result()
                    if n%100==0 or n==len(targets):
                        print("staged",n,len(targets),day,flush=True)
            except BaseException:
                for future in futures:
                    future.cancel()
                raise
    if stage_days:
        return {"staged":targets}
    reader=PublicationReader(settings)
    entries, opened=[],{}
    totals=Counter()
    for day in sorted(days):
        checkpoint=load_pointer(staged/(day+".json"))
        opened[day]=checkpoint["ref"]
        manifest=reader.json(checkpoint["ref"])
        if manifest["publication_contract"]!=ref or manifest["trade_date"]!=day:
            raise ValueError("unrelated_staged_manifest")
        totals.update(raw=manifest["raw_numeric_pairs"],target=manifest["expected"])
        entries.append((checkpoint["ref"],{k:manifest[k] for k in ("trade_date","version","expected","coverage","data")},
                        checkpoint["previous"]))
    if totals["raw"]!=passed["total"]["with_both"] or totals["target"]!=passed["total"]["target"]:
        raise ValueError(f"receipt_coverage_does_not_reconcile {dict(totals)} {passed['total']['with_both']}")
    with exclusive_file_lock(settings.state/(KIND+".publish.lock"),timeout=45):
        register_partitions(settings,entries)
        return verify_catalog(settings,days,opened,ref,passed,root)
