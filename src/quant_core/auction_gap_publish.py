"""Publish exact iFinD opening-auction pairs only on the frozen four-class roster."""
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path, PurePosixPath

import duckdb
import pandas as pd

from .auction_free_publish import SCHEMA
from .auction_gap_review import REQUESTED, alias_queries, folder, freeze
from .auction_history_publish import verify_catalog
from .auction_history_sources import load_pointer
from .auction_named_review import conflict_volumes, review_folder
from .auction_reconciled import VALID
from .bulk_month import fingerprint
from .identity_alias import ALIAS, EFFECTIVE, OFFICIAL_SHA, OLD, SECURITY_ID
from .lake import sha256
from .locking import exclusive_file_lock
from .market_factor_store import update_pointer, write_object
from .minute_source import day_reference
from .opening_auction import KIND, base_catalog, number, observation, read_auction, register_partitions
from .opening_auction import releases, request_body, stage_partition, unpack
from .published_experiments import PublicationReader


def checked_reply(reader, ref, day, method, body):
    raw = reader.json(ref)
    expected = f"raw/ifind_auction_gap_review/{KIND}/{method}/{day}/{ref['sha256']}.json"
    if (ref["path"] != expected or raw["day"] != day or raw["provider"] != "ifind_data_api"
            or raw["endpoint"] != method or raw["query"] != body or raw["response"].get("errorcode") != 0):
        raise ValueError("incorrect_dated_receipt_for_gap")
    for entry in raw["response"].get("tables") or []:
        times = entry.get("time") or []
        if (times or method != "basic_data_service") and (
                len(times) != 1 or datetime.fromisoformat(times[0]).date().isoformat() != day):
            raise ValueError("unexpected_trade_date_in_auction_response")
    return raw


def confirmed_alias(reader, day, daily, roster, original, evidence):
    if not (day < EFFECTIVE and daily.stock_code == OLD and daily.security_id == SECURITY_ID
            and not daily.identity_warning and ALIAS not in roster and evidence["day"] == day
            and evidence["original"] == OLD and evidence["alias"] == ALIAS):
        raise ValueError("historical_auction_identity_mismatch")
    reader.file(dict(path=f"reports/identity_evidence/{OFFICIAL_SHA}.pdf", sha256=OFFICIAL_SHA))
    replies = {method: checked_reply(reader, evidence["receipts"][method], day, method, body)
               for method, body in alias_queries(day)}
    pair = unpack(replies["basic_data_service"]["response"], [ALIAS]).get(ALIAS)
    series = unpack(replies["date_sequence"]["response"], [OLD, ALIAS])
    quote, = replies["history_data"]["response"]["tables"]
    fields = dict(open="open", high="high", low="low", close="close", volume="volume_shares")
    if quote["thscode"] != ALIAS or any(
            len(quote["table"].get(k, [])) != 1 or number(quote["table"][k][0]) != number(getattr(daily, col))
            for k, col in fields.items()):
        raise ValueError("historical_alias_ohlcv_mismatch")
    if (pair is None or None in pair or series.get(ALIAS) != pair
            or any(v is not None and v != p for old in (original, series.get(OLD)) if old is not None
                   for v, p in zip(old, pair, strict=True))):
        return None
    return pair, evidence["receipts"]["basic_data_service"], replies["basic_data_service"]["received_at"]


def result_row(old, daily, pair, ref, received, previous_volumes):
    if (old["status"] not in REQUESTED or old["auction_volume_shares"] is not None
            or old["auction_amount_cny"] is not None or daily.stock_code != old["stock_code"] or daily.is_suspended):
        raise ValueError("targeted_row_outside_frozen_gap")
    price, qty, amount, basis, label = observation(daily, pair)
    if not old["security_id"] or old["security_id"] != daily.security_id or daily.identity_warning:
        label = "identity_unverified"
    if old["status"] == "screen_volume_conflict":
        if not previous_volumes:
            raise ValueError("previous_dedicated_auction_volume_not_supplied")
        if label in VALID and {v for v, _ in previous_volumes} != {qty}:
            label = "dedicated_conflict"
    if label in VALID:
        old.update(auction_price=price, auction_volume_shares=qty, auction_amount_cny=amount, status=label,
                   amount_basis="provider_reported", price_basis=basis, raw_sha256=ref["sha256"],
                   received_at=received, provider_available_at=None, source_channel="basic_data_service",
                   confirmation_sha256=next((h for v, h in previous_volumes if v == qty), None))
    return label


def stage(args):
    settings, day, parent_ref, members, packets, corroboration, alias, contract_ref, staging = args
    reader = PublicationReader(settings)
    prior = reader.json(parent_ref)
    checkpoint = staging / (day + ".json")
    if checkpoint.is_file():
        entry = reader.json(load_pointer(checkpoint))
        manifest = reader.json(entry["ref"])
        if manifest["previous"] != parent_ref or manifest["publication_contract"] != contract_ref:
            raise ValueError("targeted_day_checkpoint_has_different_inputs")
        reader.file(manifest["data"])
        return entry
    roster = {r.stock_code: r for r in day_reference(settings, day, prior["daily_source"]).itertuples(index=False)}
    rows = {row["stock_code"]: row for row in read_auction(settings, parent_ref, None, 6000)}
    if prior["trade_date"] != day or rows.keys() != roster.keys() or len(rows) != prior["expected"]:
        raise ValueError("historical_day_roster_mismatch")
    disputed = {c for c, status in members.items() if status == "screen_volume_conflict"}
    other = conflict_volumes(reader, day, corroboration, disputed)
    refs = {r["sha256"]: r for r in prior["raw"] + corroboration}
    decisions = {}
    for packet in packets:
        codes, ref = packet["codes"], packet["ref"]
        raw = checked_reply(reader, ref, day, "basic_data_service", request_body(day, codes))
        pairs = unpack(raw["response"], codes)
        refs[ref["sha256"]] = ref
        for c in codes:
            row = rows[c]
            if c in decisions or row["status"] != members[c]:
                raise ValueError("wrong_security_or_prior_status")
            pair, source, received = pairs.get(c), ref, raw["received_at"]
            if members[c] == "historical_code_auction_unconfirmed":
                identity_result = confirmed_alias(reader, day, roster[c], roster, pair, alias)
                for item in alias["receipts"].values():
                    refs[item["sha256"]] = item
                if identity_result is None:
                    pair = None
                else:
                    pair, source, received = identity_result
            label = result_row(row, roster[c], pair, source, received, other.get(c, []))
            if c == OLD and alias and label in VALID:
                row["confirmation_sha256"] = alias["receipts"]["date_sequence"]["sha256"]
            decisions[c] = dict(previous=members[c], outcome=label, status=row["status"],
                                volume=row["auction_volume_shares"], price=str(row["auction_price"]) if row["auction_price"] is not None else None,
                                amount=str(row["auction_amount_cny"]) if row["auction_amount_cny"] is not None else None,
                                raw=row["raw_sha256"], confirmation=row["confirmation_sha256"])
    if decisions.keys() != members.keys():
        raise ValueError("incomplete_daily_gap_review")
    decision_ref = write_object(settings, staging / "decisions", dict(day=day, rows=decisions))
    version = fingerprint(dict(parent=parent_ref, contract=contract_ref, decisions=decision_ref))
    frame = pd.DataFrame(list(rows.values()), columns=list(SCHEMA), dtype=object)
    frame["version"] = version
    for col in ("auction_volume_shares", "free_reported_volume_shares"):
        frame[col] = pd.array(frame[col], dtype="Int64")
    for col in ("auction_price", "auction_amount_cny"):
        frame[col] = frame[col].map(lambda v: None if pd.isna(v) else str(v))
    new, _ = stage_partition(settings, day, prior["daily_source"], [refs[h] for h in sorted(refs)], version,
                             frame, SCHEMA, set(rows), publication_contract=contract_ref, previous=parent_ref,
                             inherited_original=prior["inherited_original"], raw_numeric_pairs=prior["raw_numeric_pairs"],
                             exact_pair_decisions=decision_ref)
    entry = dict(day=day, ref=new, decisions=decision_ref)
    update_pointer(checkpoint, write_object(settings, staging / "results", entry))
    return entry


def validate_candidate(settings, original, opened, decisions):
    """Prove the old and staged rows match outside the roster, and all screener evidence survives."""
    reader = PublicationReader(settings)
    months = defaultdict(list)
    for day in decisions:
        old = reader.json(original[day])
        new = reader.json(opened[day])
        months[day[:7]].append((str(reader.file(old["data"])), str(reader.file(new["data"])), old["expected"]))
    nullcols = ",".join(f"null::{t} as {c}" for c, t in SCHEMA.items())
    def source():
        return f"(select * from read_parquet(?,union_by_name=true) union all by name select {nullcols} where false)"
    revised = {"auction_price", "auction_volume_shares", "auction_amount_cny", "status", "price_basis", "amount_basis",
               "raw_sha256", "received_at", "provider_available_at", "source_channel", "confirmation_sha256"}
    def difference(cols):
        return " or ".join(f"a.{c} is distinct from b.{c}" for c in sorted(cols))
    untouched = difference(set(SCHEMA) - revised - {"version"})
    values = difference(revised)
    targets = pd.DataFrame([(day, c) for day, group in decisions.items() for c in group], columns=["day", "code"])
    count = 0
    with duckdb.connect() as db:
        db.execute("set threads=3")
        db.register("targets", targets)
        for pairs in months.values():
            before, after, ns = zip(*pairs)
            n, bad = db.execute(f"""with a as {source()}, b as {source()}
                select count(*),countif(a.stock_code is null or b.stock_code is null or {untouched}
                                     or (t.code is null and ({values})))
                from a full join b using(trade_date,stock_code) left join targets t
                 on a.trade_date=t.day::date and a.stock_code=t.code""", [list(before), list(after)]).fetchone()
            if bad or n != sum(ns):
                raise ValueError("staged_partition_changed_unrelated_rows")
            count += n
    return count


def verify_target(settings, decisions):
    expected = {(day, code): row for day, members in decisions.items() for code, row in members.items()}
    keys = pd.DataFrame(list(expected), columns=["day", "code"])
    with base_catalog(settings) as db:
        db.execute("set threads=3")
        db.register("target_keys", keys)
        rows = db.execute("""select t.day,t.code,a.status,a.auction_price,a.auction_volume_shares,
            a.auction_amount_cny,a.raw_sha256,a.confirmation_sha256,a.amount_basis,a.source_channel
            from target_keys t left join auction_base_daily a on t.day::date=a.trade_date
            and t.code=a.stock_code""").fetchall()
    checked = set()
    for day, code, status, price, qty, cash, raw, confirm, basis, channel in rows:
        target = expected[day, code]
        before = (target["status"], number(target["price"]), target["volume"], number(target["amount"]),
                  target["raw"], target["confirmation"])
        if ((day, code) in checked or (status, price, qty, cash, raw, confirm) != before
                or (status in VALID and (basis != "provider_reported" or channel != "basic_data_service"))):
            raise ValueError("live_gap_result_disagrees_with_raw_decision")
        checked.add((day, code))
    if checked != expected.keys():
        raise ValueError("targeted_live_readback_incomplete")
    return len(checked)


def publish(settings, workers=4):
    root = folder(settings)
    with exclusive_file_lock(root / "publish.lock"):
        if (root / "acceptance_latest.json").is_file():
            ref = load_pointer(root / "acceptance_latest.json")
            result = PublicationReader(settings).json(ref)
            from .auction_screen_review import active_child
            selected = active_child(settings, result["acceptance"])
            if load_pointer(review_folder(settings).parent / "published_latest.json")["ref"] != selected:
                raise ValueError("targeted_release_is_no_longer_selected")
            return result if selected == result["acceptance"] else dict(result, active_acceptance=selected)
        return publish_locked(settings, workers, root)


def publish_locked(settings, workers, root):
    reader = PublicationReader(settings)
    plan_ref, plan = freeze(settings, reader)
    capture_ref, alias_ref = (load_pointer(root / file) for file in ("capture.json", "alias.json"))
    capture, alias = reader.json(capture_ref), reader.json(alias_ref)
    if (capture["plan"] != plan_ref or alias["plan"] != plan_ref or capture["target"] != plan["target"]
            or capture["days"].keys() != plan["days"].keys()):
        raise ValueError("targeted_capture_wrong_plan")
    parent = reader.json(plan["parent"])
    original = parent["manifests"]
    base = review_folder(settings).parent
    audit_ref = load_pointer(base / "discrepant_volumes_latest.json")
    audit = reader.json(audit_ref)
    by_day = defaultdict(list)
    for ref in audit["receipts"].values():
        by_day[PurePosixPath(ref["path"]).parent.name].append(ref)
    # Old zero keys have their specific dated receipt. Only the three positive disagreements need the full day's index.
    zeros = {(d, c): audit["receipts"][digest] for d, c, _, digest in audit["zero_keys"]}
    modules = ("auction_gap_review", "auction_gap_publish", "opening_auction", "identity_alias")
    contract = dict(parent=plan["parent"], plan=plan_ref, capture=capture_ref, alias=alias_ref,
                    official_alias_document=OFFICIAL_SHA, prior_discrepancies=audit_ref,
                    method="dedicated_dated_auction_pair_v1",
                    code={n: sha256(Path(__file__).with_name(n + ".py")) for n in modules})
    contract_ref = write_object(settings, root / "contracts", contract)
    # The full digest is checked in every checkpoint. Keep the directory short on Windows.
    staging = root / "stage" / contract_ref["sha256"][:16]
    staging.mkdir(parents=True, exist_ok=True)
    jobs = []
    for day, members in sorted(plan["days"].items()):
        conflict = [c for c, st in members.items() if st == "screen_volume_conflict"]
        refs = {v["sha256"]: v for c in conflict if (v := zeros.get((day, c)))}
        if any((day, c) not in zeros for c in conflict):
            refs = {v["sha256"]: v for v in by_day[day]}
        jobs.append((settings, day, original[day], members, capture["days"][day], list(refs.values()),
                     alias if day == alias["day"] else None, contract_ref, staging))
    opened = dict(original)
    expected = Counter(parent["statuses"])
    decisions, by_reason, pending = {}, defaultdict(Counter), []
    entries = []
    with ProcessPoolExecutor(workers) as pool:
        for i, entry in enumerate(pool.map(stage, jobs, chunksize=2), 1):
            day, ref = entry["day"], entry["ref"]
            old, new = reader.json(original[day]), reader.json(ref)
            opened[day] = ref
            decisions[day] = reader.json(entry["decisions"])["rows"]
            for code, row in decisions[day].items():
                by_reason[row["previous"]][row["outcome"]] += 1
                if row["outcome"] not in VALID:
                    pending.append([day, code, row["outcome"]])
            expected.subtract(old["coverage"])
            expected.update(new["coverage"])
            entries.append((ref, {k:new[k] for k in ("trade_date","version","expected","coverage","data")}, old["version"]))
            if i % 100 == 0 or i == len(jobs):
                print("staged auction days", i, "/", len(jobs), flush=True)
    if {k:sum(v.values()) for k,v in by_reason.items()} != REQUESTED:
        raise ValueError("four_groups_do_not_reconcile")
    inspected = validate_candidate(settings, original, opened, decisions)
    total = sum(REQUESTED.values())
    if sum(expected[k] for k in VALID) != parent["usable"] + total - len(pending):
        raise ValueError("unexpected_new_formal_coverage")
    with exclusive_file_lock(settings.state / (KIND + ".publish.lock"), timeout=45):
        active = releases(settings)
        if any(active[d]["ref"] not in (old, opened[d]) for d, old in original.items()):
            raise ValueError("another_auction_publication_changed_the_input")
        register_partitions(settings, entries)
        checked = verify_target(settings, decisions)
        summary = verify_catalog(settings, original, opened, contract_ref,
                                 {"total": {"target": parent["expected"], "with_both": parent["raw_numeric"]}},
                                 base, expected_statuses=expected)
        result = dict(parent=plan["parent"], acceptance=summary["ref"], capture=capture_ref, plan=plan_ref,
                      groups=dict(by_reason), changed_days=len(entries), target=total, checked=checked,
                      pending=pending, added=total-len(pending), compared_partition_rows=inspected,
                      usable=summary["usable"], expected=summary["expected"], billed=capture["billed"],
                      alias=alias_ref)
        update_pointer(root / "acceptance_latest.json", write_object(settings, root / "acceptance", result))
    return result
