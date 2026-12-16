"""Reconcile ordinary daily iFinD evidence with a pinned, independent traded-minute audit."""

from collections import Counter, defaultdict
from datetime import datetime
import json
from math import isfinite
from pathlib import Path
import re

from . import minute_conflicts as audit
from . import minute_opening, minute_source, minute_traded_ohlc as traded
from .config import within_root
from .infra.database import memory_database
from .infra.hashing import fingerprint, sha256
from .infra.publication import PublicationReader
from .minute_source import KIND, PRICE
from .research_dataset import is_shsz_ashare

CONTRACT = "minute-crosscheck-v1"
FOLDER = KIND + "/crosscheck_v1"
MARKET = "history_data"
BASIC = "basic_data_service"
ENDPOINTS = (MARKET, BASIC)
FIELDS = (*PRICE, "volume", "amt")
MAX_CODES = 100


def query(day, codes, endpoint):
    """Use precisely the daily requests calibrated in research/minute_opening_review/ifind_data.py."""
    if (not 0 < len(codes) <= MAX_CODES or codes != sorted(set(codes))
            or any(not is_shsz_ashare(code) for code in codes)):
        raise ValueError("invalid_crosscheck_symbols")
    joined = ",".join(codes)
    if endpoint == MARKET:
        return dict(reqBody=dict(codes=joined, indicators=",".join(FIELDS), startdate=day, enddate=day,
                                 functionpara=dict(Interval="D", Fill="Blank")))
    if endpoint == BASIC:
        return dict(codes=joined, indipara=[dict(indicator=traded.COUNT, indiparams=[day])])
    raise ValueError("invalid_crosscheck_endpoint")


def request(day, codes, endpoint):
    return dict(day=day, codes=codes, endpoint=endpoint, query=query(day, codes, endpoint),
                kind="basic" if endpoint == BASIC else "market",
                upper=len(codes) * (1 if endpoint == BASIC else len(FIELDS)))


def _receipt(reader, ref, task, *, published=None):
    rec = reader.json(ref)
    day, endpoint = task["day"], task["endpoint"]
    observed = audit._published_at(rec["observed_at"])
    reply = rec["result"]
    if (rec["endpoint"] != endpoint or rec["query"] != task["query"]
            or observed < datetime.fromisoformat(day + "T15:00:00+08:00")
            or (published and observed > audit._published_at(published))
            or type(reply.get("errorcode")) is not int or reply["errorcode"] != 0
            or type(reply.get("dataVol")) is not int or not 0 <= reply["dataVol"] <= task["upper"]
            or not isinstance(reply.get("tables"), list)):
        raise ValueError("invalid_crosscheck_receipt")
    fields = FIELDS if endpoint == MARKET else (traded.COUNT,)
    if "datatype" in reply and sorted(f["itemid"] for f in reply["datatype"]) != sorted(fields):
        raise ValueError("invalid_crosscheck_datatype")
    for descriptor in reply.get("datatype", []):
        key, unit = descriptor["itemid"], descriptor.get("unit")
        allowed = {"volume": {"股", "shares"}, "amt": {"元", "人民币元", "CNY"},
                   traded.COUNT: {"笔"}}.get(key, {"元", "元/股", "CNY", "CNY/share"})
        if unit not in (None, "") and unit not in allowed:
            raise ValueError("unexpected_crosscheck_unit")
    if endpoint == BASIC:
        for info in reply.get("inputParams", {}).get("params", []):
            if info.get("function") != traded.COUNT:
                raise ValueError("invalid_crosscheck_indicator")
            for p in info["params"]:
                if p["name"] == "FD0" and p["value"] != day.replace("-", ""):
                    raise ValueError("wrong_crosscheck_count_day")
    out = {}
    for table in reply["tables"]:
        code = table["thscode"]
        if code not in task["codes"] or code in out:
            raise ValueError("unexpected_crosscheck_symbol")
        time_ok = table.get("time") == [day] if endpoint == MARKET else table.get("time", [day]) == [day]
        columns = table.get("table") or {}
        if not time_ok or not isinstance(columns, dict) or not set(columns) <= set(fields):
            raise ValueError("invalid_crosscheck_date_or_columns")
        values = {}
        for field in fields:
            cell = columns.get(field)
            if cell is None or cell == [] or cell == [None]:
                values[field] = None
            elif (not isinstance(cell, list) or len(cell) != 1 or type(cell[0]) not in (float, int)
                    or not isfinite(cell[0])):
                raise ValueError("invalid_crosscheck_cell")
            else:
                values[field] = cell[0]
        out[code] = values
    return dict(receipt=ref, observed_at=rec["observed_at"], charged=reply["dataVol"], values=out)


def _prior(reader, evidence, day):
    proof = evidence["opening_review"]
    if not proof:
        return {}
    group = traded._one(reader.json(proof["comparison"])["days"], "day", day)
    codes = sorted(item["stock_code"] for item in group["records"])
    return {ep: _receipt(reader, group["receipts"][ep], request(day, codes, ep),
                         published=evidence["published_at"]) for ep in ENDPOINTS}


def _source_day(reader, day, part, rules):
    doc = reader.json(day["manifest"])
    digest = doc.pop("payload_sha256")
    inputs = dict(contract=audit.CONTRACT, rules=rules, day=part["day"], source=part["ref"],
                  source_version=part["version"])
    evidence = doc["evidence"]
    if (doc["inputs"] != inputs or not doc["version"] == day["version"] == fingerprint(inputs)
            or doc["research_ready"] is not False or fingerprint(doc) != digest
            or doc["summary"] != audit._summary([part], evidence["rows"])):
        raise ValueError("invalid_crosscheck_evidence")
    return evidence


def load_source(settings, version, manifest_sha256):
    """Check the explicit Q017 manifest, its exact Parquet and all Q008 day bindings, without raw rescans."""
    if not all(re.fullmatch("[0-9a-f]{64}", v) for v in (version, manifest_sha256)):
        raise ValueError("invalid_crosscheck_version")
    folder = within_root(settings.reports, f"{KIND}/traded_ohlc_v1/{version}")
    path = within_root(folder, "manifest.json")
    ref = dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=manifest_sha256)
    reader = PublicationReader(settings)
    doc = reader.json(ref)
    inputs = doc["inputs"]
    rules = {Path(m.__file__).name: sha256(m.__file__) for m in (audit, minute_source, minute_opening)}
    if (inputs["contract"] != traded.CONTRACT or inputs["producer_sha256"] != sha256(traded.__file__)
            or inputs["rules"] != rules or not version == doc["version"] == fingerprint(inputs)
            or doc["research_ready"] is not False or doc["replaces_minutes"] is not False
            or reader.file(doc["data"]).parent != folder):
        raise ValueError("invalid_crosscheck_source")
    bound, report, parts = traded._scope(settings, reader, inputs["conflict_report"]["sha256"])
    if (bound != inputs["conflict_report"] or doc["registered_days"] != len(parts)
            or doc["start"] != report["start"] or doc["through"] != report["through"]):
        raise ValueError("crosscheck_wrong_scope")
    staged, items, prior, work = [], [], {}, defaultdict(list)
    for day, part in zip(report["days"], parts, strict=True):
        stamp = day["day"]
        evidence = _source_day(reader, day, part, rules)
        for row in evidence["rows"]:
            if row["trade_date"] != stamp or not is_shsz_ashare(row["stock_code"]):
                raise ValueError("crosscheck_invalid_key")
            plain, post = traded._records(reader, day, evidence, row)
            staged.extend((plain, post))
            items.append(row)
            if plain["count_basis"] == traded.INDEPENDENT:
                if stamp not in prior:
                    prior[stamp] = _prior(reader, evidence, stamp)
            elif row["category"] in ("leading_empty_quotes", "close_difference"):
                work[stamp].append(row["stock_code"])
    if doc["summary"] != traded._summary(report, staged) or report["summary"] != audit._summary(parts, items):
        raise ValueError("crosscheck_wrong_totals")
    with memory_database() as db:
        traded._stage(db, staged)
        traded._readback(db, reader.file(doc["data"]))
    batches = []
    for day in sorted(work, reverse=True):
        codes = sorted(work[day])
        for i in range(0, len(codes), MAX_CODES):
            batches.append([request(day, codes[i:i + MAX_CODES], ep) for ep in ENDPOINTS])
    return dict(manifest=ref, version=version, report=report, parts=parts, reader=reader, items=items,
                batches=batches, prior=prior, scope=doc["summary"])


def request_dir(settings, task):
    return within_root(settings.reports, f"{FOLDER}/requests/{task['day']}/{fingerprint(task)}")


def cached(settings, reader, task):
    folder = request_dir(settings, task)
    marker = folder / "attempt.json"
    receipts = list((folder / "receipts").glob("*.json"))
    if not marker.is_file():
        if receipts:
            raise ValueError("orphan_crosscheck_receipt")
        return None
    if json.loads(marker.read_bytes())["request"] != task:
        raise ValueError("wrong_crosscheck_request")
    confirmed = folder / "confirmed.json"
    if not receipts or not confirmed.is_file():
        return dict(uncertain=True)
    if len(receipts) != 1:
        raise ValueError("ambiguous_crosscheck_receipt")
    path, = receipts
    ref = dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=path.stem)
    if json.loads(confirmed.read_bytes()) != ref:
        raise ValueError("crosscheck_receipt_changed")
    return _receipt(reader, ref, task)


def inventory(settings, source):
    known, pending, uncertain = {}, [], []
    for batch in source["batches"]:
        need = []
        for task in batch:
            item = cached(settings, source["reader"], task)
            if item is None:
                need.append(task)
            elif item.get("uncertain"):
                uncertain.append(task)
            else:
                known[fingerprint(task)] = item
        if need:
            pending.append(need)
    return known, pending, uncertain


def _cents(amount):
    if amount is None or amount <= 0 or not isfinite(amount) or abs(amount * 100 - round(amount * 100)) > 1e-5:
        return None
    return round(amount * 100)


def _amount_match(panda, other, allow_truncation):
    """Match the calibrated daily rule. Truncation requires the existing minute-level proof."""
    left, right = _cents(panda), _cents(other)
    if left is None or right is None:
        return None
    if left == right:
        return "exact"
    if (left % 100 == 0 or right % 100 == 0) and abs(left - right) <= 50:
        return "within_half_yuan"
    if allow_truncation and left == right // 100 * 100:
        return "previous_cumulative_truncation"
    return None


def _price_match(panda, other):
    return bool(panda and other and all(other.get(k) is not None and other[k] > 0 and panda[k] is not None
                                        and abs(other[k] - panda[k]) <= 1e-6 for k in PRICE))


def compare(item, receipts, *, previous=False):
    """Evaluate the daily price, volume, amount and count independently. Never resolve a minute dispute."""
    plain = item["adjustments"]["plain"]
    code = item["stock_code"]
    daily = receipts.get(MARKET, {}).get("values", {}).get(code, {})
    count = receipts.get(BASIC, {}).get("values", {}).get(code, {}).get(traded.COUNT)
    reasons = []
    valid_count = count is not None and count > 0 and int(count) == count
    count_ok = valid_count and count == plain.get("sum_trades") == item["adjustments"]["post"].get("sum_trades")
    volume = daily.get("volume")
    quantity_ok = (volume is not None and volume > 0 and int(volume) == volume
                   and volume == item["daily_shares"] == plain.get("sum_vol"))
    old = plain.get("existing_review") or {}
    truncated = previous and old.get("amount_basis") == "cumulative_truncated_yuan"
    amounts = [_amount_match(v, daily.get("amt"), truncated) for v in (item["daily_cny"], plain.get("sum_amt"))]
    frozen_ok = _price_match(plain["daily_ohlc"], daily)
    traded_ok = _price_match(plain.get("traded_ohlc"), daily)
    if not valid_count:
        reasons.append("invalid_or_missing_daily_count")
    elif not count_ok:
        reasons.append("trade_count_difference")
    if not daily or any(daily.get(k) is None for k in FIELDS):
        reasons.append("incomplete_daily_quote")
    elif (min(daily[k] for k in PRICE) <= 0 or daily["high"] < max(daily["open"], daily["close"])
          or daily["low"] > min(daily["open"], daily["close"])):
        reasons.append("invalid_daily_ohlc")
    if not frozen_ok:
        reasons.append("frozen_ohlc_difference")
    if not traded_ok:
        reasons.append("traded_ohlc_difference")
    if not quantity_ok:
        reasons.append("volume_difference")
    if not all(amounts):
        reasons.append("amount_difference")
    if item["category"] == "other_gap":
        decision, reasons = "minute_gap", item["reasons"]
    elif item["category"] != "leading_empty_quotes":
        decision = "quarantined"
    elif len(receipts) != 2:
        decision = "pending"
    else:
        decision = "daily_evidence_only" if not reasons else "quarantined"
    complete = len(receipts) == 2
    if not complete and item["category"] != "other_gap":
        reasons = ["awaiting_" + ep for ep in ENDPOINTS if ep not in receipts]
    def difference(actual, expected):
        return actual - expected if actual is not None and expected is not None else None

    delta = {k: difference(daily.get(k), (plain["daily_ohlc"] or {}).get(k)) for k in PRICE}
    delta.update(shares=difference(volume, item["daily_shares"]),
                 amount_cny=difference(daily.get("amt"), item["daily_cny"]),
                 plain_trades=difference(count, plain.get("sum_trades")),
                 post_trades=difference(count, item["adjustments"]["post"].get("sum_trades")))
    return dict(trade_date=item["trade_date"], stock_code=code, security_id=item["security_id"],
                category=item["category"], original_reasons=item["reasons"], decision=decision,
                reasons=reasons, previous_review=previous, independent_daily_match=not reasons if complete else None,
                daily_count_match=count_ok if BASIC in receipts else None,
                frozen_ohlc_match=frozen_ok if MARKET in receipts else None,
                traded_ohlc_match=traded_ok if MARKET in receipts else None,
                volume_match=quantity_ok if MARKET in receipts else None,
                amount_basis=amounts, daily_ohlc=plain["daily_ohlc"],
                diagnostic_traded_ohlc=plain.get("traded_ohlc"), original_ohlc=plain["original_ohlc"],
                shares=item["daily_shares"], amount_cny=item["daily_cny"], raw_amount=plain.get("sum_amt"),
                plain_trades=plain.get("sum_trades"), post_trades=item["adjustments"]["post"].get("sum_trades"),
                ifind_quote=daily, ifind_daily_trades=count, ifind_minus_reference=delta,
                receipts={ep: r["receipt"] for ep, r in receipts.items()})



def reconcile(source, known):
    by_key = defaultdict(dict)
    for batch in source["batches"]:
        for task in batch:
            receipt = known.get(fingerprint(task))
            if receipt:
                for code in task["codes"]:
                    by_key[task["day"], code][task["endpoint"]] = receipt
    rows = []
    for item in source["items"]:
        day = item["trade_date"]
        previous = bool(item["adjustments"]["plain"].get("existing_review"))
        refs = source["prior"][day] if previous else by_key[day, item["stock_code"]]
        rows.append(compare(item, refs, previous=previous))
    return rows


def summary(rows):
    new = [r for r in rows if not r["previous_review"] and r["category"] != "other_gap"]
    finished = [r for r in new if r["independent_daily_match"] is not None]
    return dict(
        affected=len(rows), prior=sum(r["previous_review"] for r in rows),
        prior_matching=sum(r["previous_review"] and r["independent_daily_match"] is True for r in rows),
        requested_scope=len(new), both_receipts=len(finished), pending=len(new) - len(finished),
        new_daily_match=sum(r["decision"] == "daily_evidence_only" for r in finished),
        close_comparisons=sum(r["category"] == "close_difference" for r in finished),
        decisions=dict(Counter(r["decision"] for r in rows)),
        reasons=dict(Counter(why for r in finished for why in r["reasons"])),
    )
