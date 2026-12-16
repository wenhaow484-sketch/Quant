"""Versioned, strictly daily evidence. Never patch minute bars or admit a research input."""

from collections import Counter
from decimal import Decimal
from pathlib import Path
import re

from . import minute_conflicts as audit, minute_crosscheck as cross, minute_crosscheck_run as run
from . import minute_traded_ohlc as traded
from .config import within_root
from .infra.artifacts import file_reference, json_new
from .infra.database import memory_database
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader, write_object
from .minute_source import KIND, METHODS, PRICE

CONTRACT = "minute-daily-resolution-v1"
EXACT = "daily_exact"
FLOOR = "daily_integer_floor_equivalence"
RULE = "research/minute_opening_review/ifind_compare.py"


def _key(row):
    return row["trade_date"], row["stock_code"]


def _bound_receipt(settings, source, digest):
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("invalid_crosscheck_receipt_digest")
    reader = source["reader"]
    path = within_root(settings.reports, f"{cross.FOLDER}/runs/{source['version']}/{digest}.json")
    ref = dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=digest)
    receipt = reader.json(ref)
    rules = {Path(m.__file__).name: sha256(m.__file__) for m in (cross, run)}
    if (receipt["contract"] != cross.CONTRACT or receipt["source"] != source["manifest"]
            or receipt["source_version"] != source["version"] or receipt["rules"] != rules
            or receipt["registered_scope"] != source["scope"] or receipt["research_ready"] is not False
            or receipt["replaces_minutes"] is not False):
        raise ValueError("wrong_crosscheck_binding")
    finished = audit._published_at(receipt["finished_at"])
    by_key = {_key(row): row for row in receipt["rows"]}
    if len(by_key) != len(receipt["rows"]):
        raise ValueError("duplicate_crosscheck_row")
    known = {}
    # Only read references explicitly included in this historical run, even if a later run exists.
    for batch in source["batches"]:
        for task in batch:
            refs = [by_key[task["day"], code]["receipts"].get(task["endpoint"]) for code in task["codes"]]
            if not any(refs):
                continue
            saved = cross.cached(settings, reader, task)
            if (not saved or saved.get("uncertain") or any(ref != saved["receipt"] for ref in refs)
                    or audit._published_at(saved["observed_at"]) > finished):
                raise ValueError("unbound_crosscheck_response")
            known[fingerprint(task)] = saved
    recomputed = cross.reconcile(source, known)
    if fingerprint(recomputed) != fingerprint(receipt["rows"]) or cross.summary(recomputed) != receipt["summary"]:
        raise ValueError("crosscheck_receipt_does_not_replay")
    actual = receipt.get("actual", {})
    closed = bool(
        receipt["status"] == "processed" and receipt["summary"]["pending"] == 0
        and not receipt["unconfirmed"] and not receipt["blocked_by"]
        and not actual.get("unknown_billing_calls") and not actual.get("upper_bound_exceeded")
        and all(_observed(row) for row in recomputed if row["category"] != "other_gap")
    )
    return ref, by_key, closed


def _observed(row):
    values = row["ifind_quote"]
    count = row["ifind_daily_trades"]
    return (set(row["receipts"]) == set(cross.ENDPOINTS) and count is not None and count > 0
            and int(count) == count and all(values.get(k) is not None and values[k] > 0 for k in cross.FIELDS)
            and values["volume"] == int(values["volume"])
            and values["low"] <= min(values["open"], values["close"])
            and values["high"] >= max(values["open"], values["close"]))


def _cents(value):
    if value is None:
        return None
    amount = Decimal(str(value)) * 100
    return int(amount) if amount.is_finite() and amount > 0 and amount == amount.to_integral_value() else None


def _integer_proof(sources, code):
    proof = {}
    for adjustment in METHODS:
        receipt, frame = sources[adjustment][code]
        if frame is None:
            raise ValueError("missing_integer_amount_batch")
        amounts = [Decimal(str(value)) for value in frame.amount]
        whole = [v for v in amounts if v.is_finite() and v >= 0 and v == v.to_integral_value()]
        proof[adjustment] = dict(receipt=receipt["receipt"], rows=len(amounts), whole_yuan_rows=len(whole),
                                 sum_yuan=sum(map(int, whole)) if len(whole) == len(amounts) == 240 else None)
    return proof


def _close_stats(item, row):
    plain = item["adjustments"]["plain"]
    quote = row["ifind_quote"]
    day_close = row["daily_ohlc"]["close"]
    traded_close = (row["diagnostic_traded_ohlc"] or {}).get("close")
    difference = float(Decimal(str(traded_close)) - Decimal(str(day_close))) if traded_close and day_close else None
    return dict(
        daily_close_equal=day_close == quote["close"], display_close=plain["original_ohlc"]["close"],
        traded_close=traded_close, frozen_close=day_close, ifind_close=quote["close"],
        traded_minus_daily=difference, traded_minus_daily_bp=10000 * difference / day_close if difference is not None else None,
        last_traded_at=plain.get("last_traded_at"), ifind_minus_raw_shares=quote["volume"] - plain["sum_vol"],
        ifind_minus_raw_amount_cents=_difference(_cents(quote["amt"]), _cents(plain["sum_amt"])),
        ifind_minus_plain_count=row["ifind_daily_trades"] - row["plain_trades"],
        ifind_minus_post_count=row["ifind_daily_trades"] - row["post_trades"],
        first_count_or_amount_difference=item["first_count_or_amount_difference"],
        count_difference_minutes=item["raw_minute_count_differences"],
        amount_difference_minutes=item["raw_minute_amount_differences"],
    )


def _difference(a, b):
    return a - b if a is not None and b is not None else None


def _classify(item, row, proof):
    category = row["category"]
    result = dict(
        day=row["trade_date"], stock_code=row["stock_code"], security_id=row["security_id"],
        category=category, previous_decision=row["decision"], previous_review=row["previous_review"],
        prior_amount_basis=row["amount_basis"], original_reasons=row["original_reasons"],
        crosscheck_reasons=row["reasons"], independent_receipts=row["receipts"],
        original_ohlc=row["original_ohlc"], frozen_ohlc=row["daily_ohlc"],
        diagnostic_traded_ohlc=row["diagnostic_traded_ohlc"], ifind_quote=row["ifind_quote"],
        daily_shares=row["shares"], raw_shares=item["adjustments"]["plain"].get("sum_vol"),
        daily_amount_cny=row["amount_cny"], raw_amount_cny=row["raw_amount"],
        plain_trades=row["plain_trades"], post_trades=row["post_trades"],
        ifind_daily_trades=row["ifind_daily_trades"], integer_proof=proof, daily_evidence=None,
        close_impact=None, minute_status="unchanged", research_ready=False,
    )
    if category == "other_gap":
        return result | dict(level="separate_minute_gap")
    if not _observed(row):
        return result | dict(level="external_evidence_incomplete")
    quote, daily = row["ifind_quote"], row["daily_ohlc"]
    frozen, independent, raw = map(_cents, (row["amount_cny"], quote["amt"], row["raw_amount"]))
    prices_match = all(daily[k] == quote[k] for k in PRICE)
    daily_match = prices_match and quote["volume"] == row["shares"] and frozen is not None and frozen == independent
    result.update(two_daily_sources_equal=daily_match, daily_minus_raw_cents=_difference(frozen, raw))
    if category == "close_difference":
        impact = _close_stats(item, row)
        level = "other_close_conflict"
        if not impact["daily_close_equal"]:
            level = "daily_close_disagreement"
        elif (daily_match and impact["ifind_minus_plain_count"] > 0 and impact["ifind_minus_post_count"] == 0
              and impact["ifind_minus_raw_shares"] > 0):
            level = "plain_activity_shortfall"
        elif (daily_match and impact["traded_minus_daily"] and impact["display_close"] == impact["frozen_close"]
              and row["daily_count_match"] and row["volume_match"]):
            level = "last_trade_differs_from_display"
        return result | dict(level=level, close_impact=impact)
    if category != "leading_empty_quotes" or not traded._candidate(item):
        return result | dict(level="unresolved")
    # 只允许不复权的两源日四价、金额到分、股数及双口径总笔数全部严格一致。
    eligible = (daily_match and row["diagnostic_traded_ohlc"] == daily and row["volume_match"]
                and row["daily_count_match"] and row["frozen_ohlc_match"] and row["traded_ohlc_match"]
                and raw is not None and quote["volume"] == result["raw_shares"]
                and row["ifind_daily_trades"] == row["plain_trades"] == row["post_trades"])
    level = "prior_daily_rule_only" if row["independent_daily_match"] else "unresolved"
    if eligible and raw == frozen:
        level = EXACT
    elif (eligible and proof and set(proof) == set(METHODS) and 0 < frozen - raw < 100
          and raw == (frozen // 100) * 100 and all(
              p["rows"] == p["whole_yuan_rows"] == 240 and p["sum_yuan"] == frozen // 100
              for p in proof.values())):
        # 仅证实全日数值相等关系，不推断供方逐分钟舍入方式，不把差额分摊到任何时间。
        level = FLOOR
    if level in (EXACT, FLOOR):
        result["daily_evidence"] = dict(plain_ohlc=daily, shares=row["shares"], amount_cents=frozen,
                                        num_trades=row["ifind_daily_trades"])
    return result | dict(level=level)


def _summarize(rows, denominator):
    opens = [r for r in rows if r["category"] == "leading_empty_quotes"]
    closes = [r for r in rows if r["category"] == "close_difference"]
    measured = [r["close_impact"] for r in closes if r["close_impact"]]
    resolved = [r for r in opens if r["daily_evidence"]]
    floors = [r for r in resolved if r["level"] == FLOOR]
    extra = [r for r in floors if r["previous_decision"] == "quarantined"]
    return dict(
        security_days=denominator, affected=len(rows), levels=dict(Counter(r["level"] for r in rows)),
        openings=len(opens), strict_daily_only=len(resolved), strict_daily_ratio=len(resolved) / denominator,
        integer_floor=len(floors), integer_floor_gap_cents=sum(r["daily_minus_raw_cents"] for r in floors),
        newly_explained=len(extra), newly_explained_cents=sum(r["daily_minus_raw_cents"] for r in extra),
        close_quarantined=len(closes), close_ratio=len(closes) / denominator,
        close_measured=len(measured), close_daily_equal=sum(p["daily_close_equal"] for p in measured),
        close_both_daily_sources_equal=sum(r.get("two_daily_sources_equal", False) for r in closes),
        close_display_difference=sum(p["display_close"] != p["frozen_close"] for p in measured),
        close_traded_difference=sum(p["traded_minus_daily"] not in (0, None) for p in measured),
        max_abs_traded_close_difference_bp=max((abs(p["traded_minus_daily_bp"]) for p in measured
                                               if p["traded_minus_daily_bp"] is not None), default=None),
        historical_gap=sum(r["category"] == "other_gap" for r in rows),
    )



def _recompute(settings, source, pinned, rules):
    # Whole-day replays are required for linked responses. Never import later responses into a partial run.
    active = {r["trade_date"] for r in pinned.values() if r["receipts"] or r["category"] == "other_gap"}
    by_day = {d["day"]: d for d in source["report"]["days"]}
    checks = {}
    reader = source["reader"]
    with memory_database() as db:
        for part in source["parts"]:
            stamp = part["day"]
            if stamp not in active:
                continue
            proof, raw = traded._replay_day(settings, db, reader, by_day[stamp], part, rules)
            codes = {item["stock_code"] for item in proof["rows"]
                     if item["category"] == "leading_empty_quotes" and pinned[_key(item)]["receipts"]
                     and _cents(item["daily_cny"]) != _cents(item["adjustments"]["plain"]["sum_amt"])}
            if codes:
                originals = audit._sources(db, raw, raw.json(part["ref"]), codes)
                for code in codes:
                    checks[stamp, code] = _integer_proof(originals, code)
            for path, pin in raw.inputs.items():
                if path in reader.inputs and reader.inputs[path]["sha256"] != pin["sha256"]:
                    raise ValueError("inconsistent_minute_resolution_source")
                reader.inputs[path] = pin
    return [_classify(item, pinned[_key(item)], checks.get(_key(item))) |
            dict(conflict_day=by_day[item["trade_date"]]["manifest"]) for item in source["items"]]


def _publish(settings, base, rows, confirm):
    folder = within_root(settings.reports, f"{KIND}/resolution_v1/{base['version']}")
    path = within_root(folder, "manifest.json")
    reader = PublicationReader(settings)
    payload = dict(version=base["version"], research_ready=False, rows=rows)
    with exclusive_file_lock(within_root(folder, "writer.lock")):
        reused = path.exists()
        if not reused:
            data = write_object(settings, within_root(folder, "evidence"), payload)
            if reader.json(data) != payload:
                raise ValueError("minute_resolution_payload_readback")
            json_new(path, base | dict(evidence=data), before_publish=confirm)
        ref = file_reference(settings, path)
        doc = reader.json(ref)
        evidence = doc.pop("evidence")
        if (doc != base or reader.file(evidence).parent != within_root(folder, "evidence")
                or reader.json(evidence) != payload):
            raise ValueError("minute_resolution_release_changed")
        if reused:
            confirm()
        return dict(manifest=ref, evidence=evidence, reused=reused)


def resolve(settings, version, manifest_sha256, receipt_sha256, *, write=False, details=False):
    """Verify a pinned historical Q017/Q021 pair. An unfinished run may only be previewed."""
    source = cross.load_source(settings, version, manifest_sha256)
    ref, pinned, closed = _bound_receipt(settings, source, receipt_sha256)
    if write and not closed:
        raise ValueError("incomplete_minute_resolution_preview_only")
    original = source["reader"].json(source["manifest"])
    rule_path = Path(__file__).resolve().parents[2] / RULE
    inputs = dict(contract=CONTRACT, producer_sha256=sha256(__file__), traded_manifest=source["manifest"],
                  crosscheck_receipt=ref, prior_daily_comparison=RULE, prior_rule_sha256=sha256(rule_path))
    rows = _recompute(settings, source, pinned, original["inputs"]["rules"])
    result = dict(
        inputs=inputs, version=fingerprint(inputs), research_ready=False, replaces_minutes=False,
        complete_external_evidence=closed, source_version=version, start=original["start"], through=original["through"],
        registered_days=original["registered_days"], registered_only=True,
        daily_evidence_scope="plain_only", amount_rule="sum_of_240_integer_yuan_values_equals_floor_of_both_daily_amounts",
        summary=_summarize(rows, source["scope"]["security_days"]),
    )

    def confirm():
        run._check_source(settings, source)

    if write:
        result.update(_publish(settings, result, rows, confirm))
    else:
        confirm()
    if details:
        result["rows"] = rows
    return result
