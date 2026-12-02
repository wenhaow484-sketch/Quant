"""Advance only formal day partitions with newly confirmed prices, retaining the preceding publication."""

import argparse
from collections import Counter
import json

import duckdb

from disputed_minutes import PARENT_REF, review
from quant_core.config import load_settings
from quant_core.locking import exclusive_file_lock
from quant_core.market_factor_store import update_pointer, write_object
from quant_core.minute_catalog import index_day, partitions
from quant_core.minute_job import START, END, job_folder
from quant_core.minute_opening_publish import make_revision, unchanged
from quant_core.minute_source import KIND
from quant_core.published_experiments import PublicationReader


def merged_comparison(reader, previous, detail, evidence):
    comparison = reader.json(previous["comparison"])
    cases = {(r["day"], r["stock_code"]): r for r in detail["cases"]}
    added = {}
    for group in comparison["days"]:
        for row in group["records"]:
            case = cases.get((group["day"], row["stock_code"]))
            if not case:
                continue
            if not row["reasons"] or case["base"] != group["parent"] or case["raw"] != row["raw"]:
                raise ValueError("unrelated_or_previously_accepted_dispute")
            row["dispute_review"] = evidence
            row["dispute_decision"] = case["decision"]
            if case["decision"] == "accepted_open_snapshot":
                row["original_reasons"], row["reasons"] = row["reasons"], []
                row["amount_basis"] = case["amount_basis"]
                added.setdefault(group["day"], []).append(row["stock_code"])
    records = [r for g in comparison["days"] for r in g["records"]]
    passed = [r for r in records if not r["reasons"]]
    comparison["statistics"] = dict(
        checked=len(records),
        passed=len(passed),
        held=len(records) - len(passed),
        passed_dates=sum(any(not r["reasons"] for r in g["records"]) for g in comparison["days"]),
        passed_stocks=len({r["stock_code"] for r in passed}),
        amount_basis=dict(Counter(r["amount_basis"] for r in passed)),
        reasons=dict(Counter(reason for r in records for reason in r["reasons"])),
    )
    comparison["previous_comparison"] = previous["comparison"]
    comparison["dispute_review"] = evidence
    return comparison, added


def prefer_quotes(reader, previous, detail, evidence):
    comparison = reader.json(previous["comparison"])
    if (previous.get("previous") != PARENT_REF or previous.get("dispute_review") != evidence
            or comparison["statistics"]["held"] != 6):
        raise ValueError("unexpected_six_dispute_source")
    cases = {(c["day"], c["stock_code"]): c for c in detail["cases"] if c["decision"].startswith("withheld_")}
    added = {}
    for group in comparison["days"]:
        for row in group["records"]:
            if not row["reasons"]:
                continue
            case = cases.pop((group["day"], row["stock_code"]))
            if (case["raw"] != row["raw"] or case["base"] != group["parent"]
                    or case["ifind_receipts"] != group["receipts"] or row["dispute_review"] != evidence
                    or row["dispute_decision"] != case["decision"]):
                raise ValueError("preferred_quote_evidence_mismatch")
            row.update(quote_source="iFinD", num_trades_source="PandaData", original_reasons=row["reasons"],
                       reasons=[], amount_basis="ifind_native")
            added.setdefault(group["day"], []).append(row["stock_code"])
    rows = [r for g in comparison["days"] for r in g["records"]]
    if cases or sum(map(len, added.values())) != 6:
        raise ValueError("preferred_quotes_outside_six_cases")
    comparison["statistics"] = dict(checked=len(rows), passed=len(rows), held=0, source_preference=6,
                                    passed_dates=len(comparison["days"]), passed_stocks=len({r["stock_code"] for r in rows}),
                                    amount_basis=dict(Counter(r["amount_basis"] for r in rows)), reasons={})
    comparison["previous_comparison"] = previous["comparison"]
    return comparison, added


def compare_previous(reader, old, new, codes):
    with duckdb.connect(config={"threads": 1}) as db:
        for k in ("plain", "post"):
            unchanged(
                db, reader.file(old["files"][k]), reader.file(new["files"][k]), codes if k == "plain" else []
            )
        prior = str(reader.file(old["files"]["coverage"]))
        current = str(reader.file(new["files"]["coverage"]))
        columns = db.execute("describe select * exclude(version) from read_parquet(?)", [prior]).fetchall()
        names = ",".join('"' + col[0] + '"' for col in columns)
        q = f"select {names} from read_parquet(?) where not (adjustment='plain' and stock_code=any(?))"
        lost = db.execute(
            f"""with p as ({q}), n as ({q}),
            delta as ((from p except all from n) union all (from n except all from p)) select count(*) from delta""",
            [prior, codes, current, codes],
        ).fetchone()[0]
        if (
            lost
            or new["statistics"]["plain"]["rows"] - old["statistics"]["plain"]["rows"] != len(codes) * 240
        ):
            raise ValueError("other_formal_prices_or_coverage_changed")


def publish(settings, evidence, detail, *, preferred=False):
    reader = PublicationReader(settings)
    root = settings.reports / KIND / "opening_review" / "ifind"
    current_path = root / "current.json"
    existing = json.loads(current_path.read_bytes())
    current = reader.json(existing)
    parent_ref = (current["previous"] if current.get("preferred_quotes") else existing) if preferred else PARENT_REF
    previous = reader.json(parent_ref)
    merge = prefer_quotes if preferred else merged_comparison
    merged, added = merge(reader, previous, detail, evidence)
    if existing != parent_ref:
        prior_run = reader.json(existing)
        if (prior_run.get("dispute_review") != evidence or prior_run.get("previous") != parent_ref
                or bool(prior_run.get("preferred_quotes")) != preferred):
            raise ValueError("a_different_publication_is_current")
        for day in added:
            (active,) = partitions(settings, day, day)
            if active["ref"] != prior_run["partitions"][day]:
                raise ValueError("dispute_catalog_changed")
        return existing
    proof = write_object(settings, root, merged)
    updated = previous["partitions"].copy()
    job = job_folder(settings, START, END, 512)
    for g in merged["days"]:
        day = g["day"]
        if day not in added:
            continue
        prior_ref = updated.get(day, g["parent"])
        cp = job / "days" / (day + ".json")
        checkpoint = json.loads(cp.read_bytes())
        (active,) = partitions(settings, day, day)
        base = reader.json(g["parent"])
        ref, manifest = make_revision(
            settings, reader, base, g, proof, [r for r in g["records"] if not r["reasons"]]
        )
        if (
            active["ref"] not in (ref, prior_ref)
            or checkpoint["publication"] not in (ref, prior_ref)
            or checkpoint["quality_sha256"] != base["inputs"]["quality_sha256"]
        ):
            raise ValueError("active_day_or_checkpoint_has_changed")
        compare_previous(reader, reader.json(prior_ref), manifest, added[day])
        index_day(settings, ref, manifest, expected_ref=prior_ref)
        if checkpoint["publication"] != ref:
            if json.loads(cp.read_bytes()) != checkpoint:
                raise ValueError("day_checkpoint_race")
            saved = write_object(settings, root / "disputes" / "prior_checkpoints", checkpoint)
            update_pointer(cp, checkpoint | dict(publication=ref, dispute_prior_checkpoint=saved))
        updated[day] = ref
        print("indexed", day, ",".join(added[day]), flush=True)
    result = write_object(
        settings,
        root / "publications",
        dict(
            comparison=proof,
            partitions=updated,
            statistics=merged["statistics"],
            previous=parent_ref,
            dispute_review=evidence,
            added=added,
            **({"preferred_quotes": True} if preferred else {}),
        ),
    )
    if json.loads(current_path.read_bytes()) != parent_ref:
        raise ValueError("opening_report_changed_during_promotion")
    update_pointer(current_path, result)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--prefer-ifind-quotes", action="store_true",
                        help="Use cached iFinD quotes and PandaData trade counts for the six held security-days.")
    args = parser.parse_args()
    cfg = load_settings()
    root = cfg.reports / KIND / "opening_review" / "ifind"
    if args.prefer_ifind_quotes:
        reader = PublicationReader(cfg)
        current = reader.json(json.loads((root / "current.json").read_bytes()))
        evidence = current["dispute_review"]
        detail = reader.json(evidence)
        prior = reader.json(current["previous"]) if current.get("preferred_quotes") else current
        _, selected = prefer_quotes(reader, prior, detail, evidence)
        print("preferred", selected, flush=True)
    else:
        detail = review(cfg)
    print(detail["decisions"], flush=True)
    if args.write:
        with exclusive_file_lock(cfg.state / "minute_opening_review.lock", timeout=10):
            ref = evidence if args.prefer_ifind_quotes else write_object(cfg, root / "disputes", detail)
            print("Publication", publish(cfg, ref, detail, preferred=args.prefer_ifind_quotes), flush=True)
