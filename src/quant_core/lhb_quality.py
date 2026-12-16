"""龙虎榜事件、席位及逐接口覆盖。原始序号和证据随每行保留。"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
import math

import pandas as pd

from .infra.hashing import fingerprint
from .lhb_source import DETAIL, LIST
from .research_dataset import is_shsz_ashare

COMMON = {
    "trade_date": "DATE",
    "security_id": "VARCHAR",
    "stock_code": "VARCHAR",
    "type": "VARCHAR",
    "reason": "VARCHAR",
    "event_id": "VARCHAR",
    "quality": "VARCHAR",
    "source_row": "INTEGER",
    "raw_receipt_sha256": "VARCHAR",
    "received_at": "TIMESTAMPTZ",
    "available_at": "TIMESTAMPTZ",
}
EVENT = COMMON | {
    "start_date": "DATE",
    "end_date": "DATE",
    **dict.fromkeys(("amount", "volume", "amplitude", "change_rate", "deviation", "turnover"), "DOUBLE"),
}
SEAT = COMMON | {
    "side": "VARCHAR",
    "rank": "INTEGER",
    "agency": "VARCHAR",
    "b_value": "DOUBLE",
    "s_value": "DOUBLE",
    "event_match": "VARCHAR",
    "row_kind": "VARCHAR",
}
COVER = {
    "trade_date": "DATE",
    "method": "VARCHAR",
    "state": "VARCHAR",
    "raw_rows": "INTEGER",
    "target_rows": "INTEGER",
    "outside_scope": "INTEGER",
    "missing_identity": "INTEGER",
    "flagged_rows": "INTEGER",
    "unmatched_rows": "INTEGER",
    "ambiguous_rows": "INTEGER",
    "placeholder_rows": "INTEGER",
    "raw_receipt_sha256": "VARCHAR",
    "wire_bytes": "BIGINT",
    "primary_rows": "INTEGER",
    "supplement_rows": "INTEGER",
    "supplement_conflicts": "INTEGER",
    "rechecked": "BOOLEAN",
}
SCHEMAS = {"lhb_events": EVENT, "lhb_seats": SEAT, "lhb_coverage": COVER}


def as_date(value):
    return date.fromisoformat(str(value)).isoformat() if value is not None else None


def checked_number(value, issues, *, integer=False):
    if value is None:
        return None
    try:
        n = float(value)
        if math.isfinite(n) and (not integer or n.is_integer() and 0 <= n <= 2**31 - 1):
            return int(n) if integer else n
    except (TypeError, ValueError, OverflowError):
        pass
    issues.add("invalid_number")
    return None


def quality_day(day, pool, frames, receipts):
    rows = {"lhb_events": [], "lhb_seats": [], "lhb_coverage": []}
    by_reason = defaultdict(list)
    business_keys = Counter()
    for method, table in ((LIST, "lhb_events"), (DETAIL, "lhb_seats")):
        ref, rec = receipts[method]
        frame = frames[method].astype(object).where(frames[method].notna(), None)
        coverage = dict(
            trade_date=day,
            method=method,
            raw_rows=len(frame),
            target_rows=0,
            outside_scope=0,
            missing_identity=0,
            flagged_rows=0,
            unmatched_rows=0,
            ambiguous_rows=0,
            placeholder_rows=0,
            raw_receipt_sha256=ref["sha256"],
            wire_bytes=rec["wire_bytes"],
            primary_rows=rec.get("rows", len(frame)),
            supplement_rows=rec.get("supplement_rows", 0),
            supplement_conflicts=rec.get("supplement_conflicts", 0),
            rechecked=rec.get("rechecked", False),
        )
        for i, v in enumerate(frame.to_dict("records")):
            code = v["symbol"]
            if not is_shsz_ashare(code):
                coverage["outside_scope"] += 1
                continue
            issues = set()
            identity = pool.get(code)
            if not identity:
                issues.add("unresolved_identity")
                coverage["missing_identity"] += 1
            if code not in pool:
                issues.add("outside_frozen_universe")
            if not v["type"] or not v["reason"]:
                issues.add("missing_event_description")
            key = (code, v["type"], v["reason"])
            row = dict(
                trade_date=day,
                security_id=identity,
                stock_code=code,
                type=v["type"],
                reason=v["reason"],
                source_row=v.get("__ordinal", i),
                raw_receipt_sha256=v.get("__receipt", ref["sha256"]),
                received_at=v.get("__observed", rec["observed_at"]),
                available_at=None,
                event_id=None,
            )
            if method == LIST:
                for col in ("start_date", "end_date"):
                    try:
                        row[col] = as_date(v[col])
                    except (TypeError, ValueError):
                        row[col] = None
                        issues.add("invalid_event_window")
                begin, end = row["start_date"], row["end_date"]
                if not begin or not end:
                    issues.add("unknown_event_window")
                elif begin > end or end > day:
                    issues.add("invalid_event_window")
                for col in ("amount", "volume", "amplitude", "change_rate", "deviation", "turnover"):
                    row[col] = checked_number(v[col], issues)
                business = fingerprint([day, *key, begin, end])
                business_keys[business] += 1
                row["event_id"] = business
                by_reason[key].append(row)
            else:
                side = v["side"]
                rank = checked_number(v["rank"], issues, integer=True)
                placeholder = all(v[f] is None for f in ("side", "rank", "agency", "b_value", "s_value"))
                if placeholder:
                    issues.add("seat_fields_unavailable")
                    coverage["placeholder_rows"] += 1
                elif side not in ("buy", "sell", "cum"):
                    issues.add("unknown_side")
                if side in ("buy", "sell") and (rank is None or rank < 1 or not v["agency"]):
                    issues.add("missing_rank_or_seat")
                row.update(
                    row_kind="source_placeholder"
                    if placeholder
                    else "cumulative"
                    if side == "cum"
                    else "ranked_seat"
                    if side in ("buy", "sell")
                    else "unclassified",
                    side=side,
                    rank=rank,
                    agency=v["agency"],
                    b_value=checked_number(v["b_value"], issues),
                    s_value=checked_number(v["s_value"], issues),
                )
                candidates = by_reason[key]
                if len(candidates) == 1 and identity and v["type"] and v["reason"]:
                    row.update(event_id=candidates[0]["event_id"], event_match="matched")
                elif candidates:
                    row["event_match"] = "ambiguous" if len(candidates) > 1 else "unresolved_identity_or_key"
                    coverage["ambiguous_rows"] += 1
                else:
                    row["event_match"] = "no_matching_event"
                    coverage["unmatched_rows"] += 1
            row["quality"] = ",".join(sorted(issues)) or "ok"
            rows[table].append(row)
        if method == LIST:
            for row in rows[table]:
                if business_keys[row["event_id"]] > 1:
                    row["event_id"] = None
                    row["quality"] = (
                        "duplicate_event_key"
                        if row["quality"] == "ok"
                        else row["quality"] + ",duplicate_event_key"
                    )
        coverage["target_rows"] = len(rows[table])
        coverage["flagged_rows"] = sum(r["quality"] != "ok" for r in rows[table])
        coverage["state"] = "received" if rows[table] else "empty_unverified"
        if coverage["placeholder_rows"]:
            coverage["state"] = (
                "seat_fields_unavailable"
                if coverage["placeholder_rows"] == coverage["target_rows"]
                else "contains_placeholders"
            )
        rows["lhb_coverage"].append(coverage)
    return rows
