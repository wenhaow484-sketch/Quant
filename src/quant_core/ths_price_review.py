"""Offline provenance checks for the fixed cloud index price gaps. Never writes the THS catalogue."""

from collections import defaultdict
import json
from pathlib import Path

from . import ths_index_job as job, ths_index_provider as vendor, ths_index_store as store
from .config import within_root
from .infra.hashing import fingerprint, sha256
from .infra.publication import PublicationReader

KIND = "ths_price_review_v1"
CODE = "885362.TI"
DAYS = ("2025-01-09", "2025-01-08", "2025-01-07", "2024-12-04", "2024-12-03",
        "2024-12-02", "2024-11-29", "2024-11-28", "2024-10-11", "2024-09-03")
ALREADY_TRIED = DAYS[-2:]
PRICES = ("pre_close", "open", "high", "low", "close")


def query(day):
    if day not in DAYS:
        raise ValueError("outside_review_scope")
    return dict(reqBody=dict(codes=CODE, indicators=",".join(vendor.HQ_FIELDS), startdate=day,
                             enddate=day, functionpara={"Fill": "Blank"}))


def _raw_history(settings):
    # Include superseded partitions and any raw responses stranded before publication.
    with store.connect_catalog(settings, read_only=True) as db:
        registered = {r[0] for r in db.execute("select distinct receipt_id from partitions").fetchall()}
        candidates = {r[0] for r in db.execute(
            "select distinct receipt_id from partitions where domain in ('quotes','quote_checks') "
            "and last_date>=? and first_date<=?", [DAYS[-1], DAYS[0]]).fetchall()}
    root = within_root(settings.raw, store.KIND)
    found = {p.name[:-8] for p in root.glob("*/*.json.gz")}
    if candidates - found:
        raise ValueError("missing_historical_receipt")
    history = defaultdict(list)
    for receipt in sorted(candidates | (found - registered)):
        raw = store._decoded(settings, receipt)
        if raw["domain"] != "quotes":
            continue
        params = raw["params"]
        if CODE not in params["codes"]:
            continue
        lo, hi = params["start"], params["end"]
        for day in DAYS:
            if lo <= day <= hi:
                history[day].append(dict(receipt_id=receipt, start=lo, end=hi,
                                         single_day=lo == hi, registered=receipt in registered))
    return history


def _official(settings, row):
    day = row["trade_date"]
    raw = store._decoded(settings, row["receipt_id"])
    args = raw["params"]
    if raw["domain"] != "quotes" or CODE not in args["codes"] or not args["start"] <= day <= args["end"]:
        raise ValueError("wrong_historical_query")
    records = [r for r in raw["response"]["tables"] if r["thscode"] == CODE]
    parsed = vendor.quote_rows(dict(errorcode=raw["response"]["errorcode"], tables=records),
                               [CODE], args["start"], args["end"])
    original, = [r for r in parsed if r["trade_date"] == day]
    for field in store.QUOTE_FIELDS:
        if original[field] != row["hq_amount" if field == "amount" else field]:
            raise ValueError("historical_quote_mismatch")
    job._verify_row(original)
    return {k: row[k] for k in store.QUOTE_FIELDS}


def source(settings):
    calendar = job.trading_days(settings, DAYS[-1], DAYS[0])
    life = job._universe(settings, False, [CODE])[CODE]
    if not all(d in calendar and job._active(life, d) for d in DAYS):
        raise ValueError("unexpected_index_lifetime_or_calendar")
    matches = store._quote_query(settings, DAYS[-1], DAYS[0],
                                 "select * from quotes where index_code=? and trade_date=any(?)",
                                 [CODE, list(DAYS)])
    if len(matches) != len(DAYS) or {x["trade_date"] for x in matches} != set(DAYS):
        raise ValueError("incomplete_review_source")
    history = _raw_history(settings)
    days = {}
    for row in matches:
        day = row["trade_date"]
        values = _official(settings, row)
        if not any(x["receipt_id"] == row["receipt_id"] and x["registered"] for x in history[day]):
            raise ValueError("unbound_historical_quote")
        days[day] = dict(values=values, receipt_id=row["receipt_id"], attempts=history[day],
                         amount_receipt_id=row["amount_receipt_id"])
    return days


def _reason(day, entry):
    if day in ALREADY_TRIED or any(r["single_day"] for r in entry["attempts"]):
        return "single_day_already_requested"
    v = entry["values"]
    if (not v["pre_close"] or v["pre_close"] != v["close"]
            or any(v[k] is not None for k in ("open", "high", "low", "volume", "amount"))):
        return "baseline_no_longer_matches"
    return None


def _result(day, before, reply):
    if reply.get("service_failure"):
        return dict(status="provider_failure", reason=reply["service_failure"])
    payload = reply["payload"]
    if (type(payload.get("errorcode")) is not int or payload["errorcode"] != 0
            or type(payload.get("dataVol")) is not int or not 0 <= payload["dataVol"] <= 7):
        return dict(status="uncertain_or_invalid_billing")
    try:
        tables = payload["tables"]
        if len(tables) > 1 or (tables and (tables[0]["time"] != [day]
                                          or set(tables[0]["table"]) != set(vendor.HQ_FIELDS))):
            raise ValueError("unexpected_shape")
        rows = vendor.quote_rows(payload, [CODE], day, day)
        if not rows:
            return dict(status="empty_response")
        row, = rows
        values = {k: row[k] for k in store.QUOTE_FIELDS}
        changed = {k: dict(before=before[k], after=v) for k, v in values.items() if v != before[k]}
        result = dict(values=values, differences=changed)
        job._verify_row(row)
        if "datatype" in payload:
            fields = [x["itemid"] for x in payload["datatype"]]
            if sorted(fields) != sorted(vendor.HQ_FIELDS):
                raise ValueError("unexpected_metadata")
            for item in payload["datatype"]:
                field, unit = item["itemid"], item.get("unit")
                allowed = {"volume": ("股", "shares"), "amt": ("元", "CNY")}.get(field, ("点", "指数点"))
                if unit and unit not in allowed:
                    raise ValueError("incompatible_unit")
        if any(v is not None and values[k] != v for k, v in before.items()):
            status = "existing_value_conflict"
        elif any(not values[k] for k in PRICES):
            status = "price_still_missing"
        elif payload["dataVol"] < sum(x is not None for x in values.values()):
            status = "uncertain_or_invalid_billing"
        elif values["volume"] is not None and values["amount"] is not None and (
                bool(values["volume"]) != bool(values["amount"])):
            status = "inconsistent_activity"
        else:
            status = "complete_price_candidate"
        return result | dict(status=status)
    except (TypeError, KeyError, IndexError, ValueError, OverflowError):
        return dict(status="invalid_response")


def folder(settings, suffix):
    return within_root(settings.reports, KIND + "/" + suffix)


def attempt(settings, day):
    if day not in DAYS:
        raise ValueError("outside_review_scope")
    return folder(settings, "requests/" + day)


def rules():
    runner = Path(__file__).with_name("ths_price_review_run.py")
    return {Path(f).name: sha256(f) for f in (__file__, runner, vendor.__file__, job.__file__)}


def replay(settings, ref, original):
    reader = PublicationReader(settings)
    report = reader.json(ref)
    if reader.file(ref) != folder(settings, "runs/" + ref["sha256"] + ".json"):
        raise ValueError("invalid_review_path")
    day = report["day"]
    target = attempt(settings, day)
    if (report["kind"] != KIND or report["index_code"] != CODE or report["rules"] != rules()
            or report["original"] != original[day] or _reason(day, original[day])
            or report["research_ready"] is not False or report["replaces_partition"] is not False
            or reader.file(report["marker"]) != target / "attempt.json"
            or reader.file(report["reply"]) != target / "replies" / (report["reply"]["sha256"] + ".json")):
        raise ValueError("stale_or_mismatched_price_evidence")
    marker = reader.json(report["marker"])
    reply = reader.json(report["reply"])
    if (marker["endpoint"] != "history_data" or marker["request"] != query(day)
            or marker["plan_sha256"] != report["plan_sha256"] or reply["marker"] != report["marker"]
            or report["decision"] != _result(day, original[day]["values"], reply)
            or json.loads((target / "confirmed.json").read_bytes()) != ref):
        raise ValueError("changed_review_decision")
    reader.confirm_unchanged()
    return report


def inventory(settings):
    original = source(settings)
    excluded, completed, pending = {}, {}, []
    blocked = None
    for day in DAYS:
        reason = _reason(day, original[day])
        target = attempt(settings, day)
        if reason:
            excluded[day] = reason
        elif (target / "confirmed.json").is_file():
            ref = json.loads((target / "confirmed.json").read_bytes())
            record = replay(settings, ref, original)
            if record["day"] != day:
                raise ValueError("wrong_review_day")
            status = record["decision"]["status"]
            completed[day] = dict(status=status, receipt=ref)
            if status != "complete_price_candidate":
                blocked = "no_confirmed_price_improvement"
        elif target.exists():
            excluded[day] = "attempt_without_confirmation"
            blocked = "unconfirmed_attempt"
        else:
            pending.append(day)
    selected = pending[0] if pending and not blocked else None
    snapshot = dict(kind=KIND, index_code=CODE, rules=rules(), original=original, excluded=excluded,
                    completed=completed, selected=selected)
    return dict(plan_sha256=fingerprint(snapshot), excluded=excluded, completed=completed,
                pending=pending, selected=selected, blocked_by=blocked), original
