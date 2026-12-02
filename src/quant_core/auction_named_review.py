"""Reconcile low-volume screener observations with a completed batch of named auction receipts."""

from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path, PurePosixPath

import duckdb
import pandas as pd

from .auction_exact_audit import source_db
from .auction_history_publish import verify_catalog
from .auction_history_sources import load_pointer
from .auction_preview import CODE, check_calibration, scoped_preview_rows
from .auction_reconciled import PUBLISHED_SCHEMA, VALID, named_candidate
from .bulk_month import fingerprint
from .lake import sha256, utc_now
from .locking import exclusive_file_lock
from .market_factor_store import update_pointer, write_object
from .minute_source import day_reference
from .opening_auction import FIELDS, KIND, catalog, number, read_auction, register_partitions, releases, stage_partition
from .published_experiments import PublicationReader


REVIEW_SCHEMA = dict(PUBLISHED_SCHEMA, named_review_outcome="VARCHAR", named_review_raw_sha256="VARCHAR")
REVIEWABLE = {"screen_only_unconfirmed", "screen_volume_conflict", "screen_amount_unverified"}
CHANNEL = "stock_mcp_named_review"


def review_folder(settings):
    return settings.reports / KIND / "jobs" / "mcp_20130104_20261127" / "preview" / "recent_publication" / "zero_review"


def eligible(old):
    shares = number(old["screen_volume_as_reported"])
    return (old["status"] in REVIEWABLE and shares is not None and shares == shares.to_integral_value()
            and 1 <= shares <= 10000)


def apply_observation(old, item, corroboration):
    """Update just this pending row. Both numeric columns stay null for an unresolved observation."""
    if not eligible(old) or old["auction_volume_shares"] is not None or old["auction_amount_cny"] is not None:
        raise ValueError("named_review_would_replace_prior_usable_or_unrequested_stock")
    status = item.values[4]
    if not item.valid:
        label = "blank" if status == "missing_value" else "unverified"
    elif old["status"] == "screen_volume_conflict" and {v for v, _ in corroboration} != {item.values[1]}:
        label = "competing_dedicated"
    else:
        price, shares, amount, basis, status = item.values
        if shares == 0:
            label = "corroborated_zero" if corroboration else "named_zero"
        else:
            label = "positive_agrees" if shares == number(old["screen_volume_as_reported"]) else "positive_revised"
        old.update(auction_price=price, auction_volume_shares=shares, auction_amount_cny=amount,
                   price_basis=basis, amount_basis=item.basis, status=status, raw_sha256=item.digest,
                   received_at=item.received, provider_available_at=None, source_channel=CHANNEL,
                   confirmation_sha256=next((h for v, h in corroboration if v == shares), None))
    old.update(named_review_outcome=label, named_review_raw_sha256=item.digest)
    return label


def freeze_receipts(settings, root, progress, plan_ref, plan, reader):
    """Seal the completed collector ledger and check every requested key against the immutable roster."""
    answered = defaultdict(lambda: defaultdict(list))
    asked = {}
    attempts = Counter()
    raw_by_tier = defaultdict(Counter)
    with closing(source_db(settings.state / "ifind_mcp_auction_screen_review.sqlite")) as db:
        db.execute("begin")
        if db.execute("select plan from boundary").fetchone() != (plan_ref["sha256"],):
            raise ValueError("named_review_ledger_plan_mismatch")
        for day, codes, tier, result in db.execute("select day,codes,tier,result from packets order by id"):
            if result is None:
                raise ValueError("named_review_has_unsettled_requests")
            attempts[result] += 1
            batch = codes.split(",")
            if not 1 <= len(batch) <= 20 or len(set(batch)) != len(batch):
                raise ValueError("named_review_invalid_request_size")
            for code in batch:
                if asked.setdefault((day, code), tier) != tier:
                    raise ValueError("named_review_inconsistent_priority")
        counts = Counter()
        sql = """select r.day,r.code,p.day,p.codes,p.result,p.path,p.sha,r.kind
                 from results r join packets p on p.id=r.packet order by r.day,p.id,r.code"""
        for day, code, requested_day, codes, result, path, digest, kind in db.execute(sql):
            if day != requested_day or code not in codes.split(",") or result != "ok":
                raise ValueError("named_review_ledger_receipt_mismatch")
            if path != f"raw/ifind_mcp/{KIND}/{day}/{digest}.json":
                raise ValueError("unexpected_named_review_receipt_location")
            answered[day][path, digest, codes].append(code)
            counts[kind] += 1
            raw_by_tier[asked[day,code]][kind] += 1
    if (sum(counts.values()) != progress["answered"] or dict(counts) != progress["counts"]
            or sum(attempts.values()) != progress["requests"]):
        raise ValueError("named_review_final_counts_do_not_reconcile")
    keys = pd.DataFrame([(d,c,t) for (d,c),t in asked.items()], columns=["day", "code", "tier"])
    plan_file = reader.file(plan["data"])
    if not keys.empty:
        with duckdb.connect() as db:
            db.register("asked", keys)
            hits, unique_hits = db.execute("""select count(*),count(distinct (t.day,t.code))
                 from asked join read_parquet(?) t using(day,code,tier)
                 where screen_shares between 1 and 10000""", [str(plan_file)]).fetchone()
            if hits != len(keys) or hits != unique_hits:
                raise ValueError("named_review_request_outside_target")
    day_refs = {}
    for day, groups in answered.items():
        packets = [dict(ref=dict(path=p,sha256=h), asked=codes.split(","), returned=members)
                   for (p,h,codes),members in groups.items()]
        day_refs[day] = write_object(settings, root / "batches", dict(day=day,packets=packets))
    cutoff_day = datetime.fromisoformat(progress["cutoff"]).date()
    five_years = cutoff_day.replace(year=cutoff_day.year-5).isoformat()
    one_year = cutoff_day.replace(year=cutoff_day.year-1).isoformat()
    with duckdb.connect() as db:
        rows = db.execute("""select case when day<? then 'earlier' when day<? then 'years_two_to_five'
                         else 'latest_year' end as window, count(*) from read_parquet(?) group by 1""",
                          [five_years,one_year,str(plan_file)]).fetchall()
    windows = {k:dict(target=n,answered=0) for k,n in rows}
    for day,groups in answered.items():
        window = "earlier" if day < five_years else "years_two_to_five" if day < one_year else "latest_year"
        windows[window]["answered"] += sum(len(members) for members in groups.values())
    archived = dict(plan=plan_ref, target=plan["target"], asked=len(asked), answered=sum(counts.values()),
                    raw_counts=dict(counts), attempts=dict(attempts), phase=progress["phase"],
                    started=progress["started"], ended=progress["updated"], cutoff=progress["cutoff"],
                    peak=progress["observed_peak"], days=day_refs, raw_by_priority=dict(raw_by_tier),
                    free_account_windows=windows)
    return write_object(settings, root / "captures", archived), archived


def conflict_volumes(reader, day, references, wanted):
    """Read independent dated volume or the explicit 09:30 bar for prior source disagreements."""
    output = defaultdict(list)
    if not wanted:
        return output
    for ref in references:
        raw = reader.json(ref)
        channel = raw["endpoint"]
        if (channel not in {"date_sequence", "high_frequency"} or raw["provider"] != "ifind_data_api"
                or raw["response"]["errorcode"] != 0):
            raise ValueError("invalid_independent_review_source")
        query = raw["query"]
        options = query["functionpara"]
        if channel == "date_sequence":
            if (query["startdate"] != day or query["enddate"] != day or options.get("Fill") != "Blank"
                    or FIELDS[0] not in {f["indicator"] for f in query["indipara"]}):
                raise ValueError("unexpected_independent_daily_volume_query")
        else:
            stamp = day + " 09:30:00"
            if (query["starttime"] != stamp or query["endtime"] != stamp or options.get("Fill") != "Original"
                    or options.get("CPS") != "no" or "volume" not in query["indicators"].split(",")):
                raise ValueError("unexpected_independent_opening_minute_query")
        allowed = set(query["codes"].split(",")) & wanted
        for entry in raw["response"].get("tables") or []:
            code = entry["thscode"]
            if code not in allowed:
                continue
            times = entry["time"]
            target = "00:00:00" if channel == "date_sequence" else "09:30:00"
            field = FIELDS[0] if channel == "date_sequence" else "volume"
            values = entry["table"][field]
            for stamp, value in zip(times, values, strict=True):
                dt = datetime.fromisoformat(stamp)
                if dt.date().isoformat() != day or dt.strftime("%H:%M:%S") != target:
                    continue
                qty = number(value)
                if qty is not None and qty >= 0 and qty == qty.to_integral_value():
                    output[code].append((int(qty), ref["sha256"]))
    if output.keys() != wanted:
        raise ValueError("missing_independent_evidence_for_prior_volume_conflict " + day)
    return output


def stage_day(args):
    settings, day, prior_ref, batch_ref, independent, contract_ref, staged = args
    reader = PublicationReader(settings)
    prior = reader.json(prior_ref)
    day_batch = reader.json(batch_ref)
    if prior["trade_date"] != day or day_batch["day"] != day:
        raise ValueError("wrong_named_review_partition")
    checkpoint = staged / (day + ".json")
    if checkpoint.is_file():
        recorded = load_pointer(checkpoint)
        manifest = reader.json(recorded["ref"])
        if manifest["previous"] != prior_ref or manifest["publication_contract"] != contract_ref or manifest["named_batches"] != batch_ref:
            raise ValueError("named_review_checkpoint_inputs_changed")
        reader.file(manifest["data"])
        return recorded
    rows = {r["stock_code"]:r for r in read_auction(settings, prior_ref, None, 6000)}
    daily = {r.stock_code:r for r in day_reference(settings, day, prior["daily_source"]).itertuples(index=False)}
    if rows.keys() != daily.keys() or len(rows) != prior["expected"]:
        raise ValueError("named_review_frozen_daily_roster_changed")
    packets = day_batch["packets"]
    requested = [c for p in packets for c in p["returned"]]
    if len(requested) != len(set(requested)) or not set(requested).issubset(rows):
        raise ValueError("named_review_duplicate_or_unknown_member")
    unresolved = {c for c in requested if rows[c]["status"] == "screen_volume_conflict"}
    confirmations = conflict_volumes(reader, day, independent, unresolved)
    refs = {p["sha256"]:p for p in prior["raw"]}
    for ref in independent:
        refs[ref["sha256"]] = ref
    counts = Counter()
    for packet in packets:
        ref = packet["ref"]
        refs[ref["sha256"]] = ref
        raw = reader.json(ref)
        named_codes = CODE.findall(raw["query"])
        if (raw["provider"] != "ifind_stock_mcp" or raw["endpoint"] != "get_stock_performance"
                or raw["requested_day"] != day or named_codes != packet["asked"]):
            raise ValueError("named_review_raw_request_scope_mismatch")
        pairs = scoped_preview_rows(raw, day, set(named_codes), daily)
        for code in packet["returned"]:
            candidate = named_candidate(daily[code], pairs[code], CHANNEL, ref["sha256"], raw["received_at"])
            label = apply_observation(rows[code], candidate, confirmations.get(code, ()))
            counts[label] += 1
    version = fingerprint(dict(prior=prior_ref, batch=batch_ref, contract=contract_ref, day=day))
    frame = pd.DataFrame(list(rows.values()), columns=list(REVIEW_SCHEMA), dtype=object)
    frame["version"] = version
    frame["auction_volume_shares"] = pd.array(frame["auction_volume_shares"], dtype="Int64")
    for field in ("auction_price", "auction_amount_cny"):
        frame[field] = frame[field].map(lambda v: None if pd.isna(v) else str(v))
    newly_accepted = sum(counts[k] for k in ("corroborated_zero","named_zero","positive_agrees","positive_revised"))
    previously_usable = sum(prior["coverage"].get(k,0) for k in VALID)
    if int(frame.status.isin(VALID).sum()) != previously_usable + newly_accepted:
        raise ValueError("named_review_verified_counts_do_not_reconcile")
    ref, _ = stage_partition(settings,day,prior["daily_source"],[refs[h] for h in sorted(refs)],version,frame,
                             REVIEW_SCHEMA,set(rows),previous=prior_ref,inherited_original=prior["inherited_original"],
                             publication_contract=contract_ref,raw_numeric_pairs=prior["raw_numeric_pairs"],
                             named_batches=batch_ref,review_counts=dict(counts),preserved_usable=previously_usable)
    result = dict(day=day,ref=ref,counts=dict(counts),prior_version=prior["version"])
    update_pointer(checkpoint,result)
    return result


def publish_named_review(settings, workers=3):
    root = review_folder(settings)
    reader = PublicationReader(settings)
    from .auction_free_review import folder as free_folder
    followup=free_folder(settings)/"acceptance_latest.json"
    if followup.is_file():
        completed=reader.json(load_pointer(root/"acceptance_latest.json"))
        latest=reader.json(load_pointer(followup))
        from .auction_gap_review import active_after_gap_review
        active_ref = active_after_gap_review(settings, latest["acceptance"])
        if (latest["parent"]!=completed["acceptance"] or
                load_pointer(root.parent/"published_latest.json")["ref"]!=active_ref):
            raise ValueError("free_review_has_another_named_parent")
        selected=releases(settings)
        active=reader.json(active_ref)
        if any(selected[d]["ref"]!=r for d,r in active["manifests"].items()):
            raise ValueError("active_auction_catalog_differs_from_free_review")
        return dict(completed,active_acceptance=active_ref,active_usable=active["usable"])
    progress = load_pointer(root / "progress.json")
    if progress["phase"] == "capturing" or progress["in_flight"]:
        raise ValueError("named_review_collection_still_running")
    plan_ref = load_pointer(root / "target.json")
    if progress["plan"] != plan_ref:
        raise ValueError("named_review_progress_plan_mismatch")
    plan = reader.json(plan_ref)
    parent = reader.json(plan["parent"])
    calibration = reader.json(parent["publication_contract"])["precision"]
    check_calibration(reader, calibration)
    provenance = load_pointer(root.parent / "discrepant_volumes_latest.json")
    evidence = reader.json(provenance)
    if evidence["publication"] != plan["parent"]:
        raise ValueError("named_review_source_audit_has_different_parent")
    source_by_day = defaultdict(list)
    for ref in evidence["receipts"].values():
        source_by_day[PurePosixPath(ref["path"]).parent.name].append(ref)
    captured_ref, captured = freeze_receipts(settings,root,progress,plan_ref,plan,reader)
    modules = ("auction_named_review", "auction_preview", "auction_reconciled", "minute_source", "opening_auction")
    common = dict(parent=plan["parent"], capture=captured_ref, precision=calibration, disputed_volumes=provenance,
                  method="named_review_of_low_screener_volume_v1", base_contract=parent["publication_contract"],
                  code={m:sha256(Path(__file__).with_name(m+".py")) for m in modules})
    contract_ref = write_object(settings,root/"contracts",common)
    stage = root / "staged" / contract_ref["sha256"]
    stage.mkdir(parents=True, exist_ok=True)
    original = parent["manifests"]
    runs = [(settings,d,original[d],batch,source_by_day[d],contract_ref,stage)
            for d,batch in sorted(captured["days"].items())]
    prepared = []
    with ProcessPoolExecutor(workers) as pool:
        for i, entry in enumerate(pool.map(stage_day, runs, chunksize=2), start=1):
            prepared.append(entry)
            if i % 150 == 0 or i == len(runs):
                print("review partitions",i,"/",len(runs),flush=True)
    opened = dict(original)
    entries, totals = [], Counter()
    expected_statuses = Counter(parent["statuses"])
    for item in prepared:
        manifest = reader.json(item["ref"])
        opened[item["day"]] = item["ref"]
        totals.update(item["counts"])
        expected_statuses.subtract(reader.json(original[item["day"]])["coverage"])
        expected_statuses.update(manifest["coverage"])
        entries.append((item["ref"],manifest,item["prior_version"]))
    if sum(totals.values()) != captured["answered"]:
        raise ValueError("named_review_replayed_count_mismatch")
    new_zero = totals["corroborated_zero"] + totals["named_zero"]
    new_positive = totals["positive_agrees"] + totals["positive_revised"]
    if (expected_statuses["no_trade"] != parent["statuses"]["no_trade"] + new_zero
            or expected_statuses["traded"] != parent["statuses"]["traded"] + new_positive):
        raise ValueError("named_review_staged_totals_do_not_match_confirmed_results")
    with exclusive_file_lock(settings.state/(KIND+".publish.lock"), timeout=45):
        existing = releases(settings)
        if any(existing[d]["ref"] not in (opened[d], original[d]) for d in original):
            raise ValueError("named_review_formal_version_has_moved")
        register_partitions(settings,entries)
        base_counts = {"total":{"target":parent["expected"],"with_both":parent["raw_numeric"]}}
        result = verify_catalog(settings,original,opened,contract_ref,base_counts,root.parent,
                                expected_statuses=expected_statuses)
    summary = dict(target=plan["target"], requested=captured["asked"], answered=captured["answered"],
                   unrequested=plan["target"]-captured["asked"], missing_reply=captured["asked"]-captured["answered"],
                   counts=dict(totals), new_zero=new_zero, new_positive=new_positive, usable=result["usable"],
                   cut_off=captured["cutoff"], ended=captured["ended"], captured=captured_ref, acceptance=result["ref"],
                   parent=plan["parent"], changed_days=len(entries), target_days=len(original), peak=captured["peak"],
                   free_account_windows=captured["free_account_windows"])
    final_ref = write_object(settings,root/"acceptance",summary)
    update_pointer(root/"acceptance_latest.json",final_ref)
    return summary
