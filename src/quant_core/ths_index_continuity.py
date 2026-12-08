"""Side-by-side checks of the independently licensed THS REST service, without switching sources."""
import json
import math
import os
from datetime import datetime, time

from . import http_guard, ths_index_store as store
from .ths_index_job import CHINA
from .ths_index_members import read_members

HOST = "fuyao.aicubes.cn"
SAMPLES = ("886058.TI", "886040.TI", "885459.TI", "881271.TI")
COLUMNS = {"trade_date": "VARCHAR", "index_code": "VARCHAR", "matched": "BOOLEAN",
           "primary_count": "INTEGER", "alternate_count": "INTEGER", "receipt_id": "VARCHAR"}


def _payload(session, key, path, params):
    url = http_guard.validate_https_url(f"https://{HOST}/api/a-share-index/{path}", allowed_hosts={HOST})
    with session.get(url, params=params, headers={"X-api-key": key}, stream=True, allow_redirects=False,
                     timeout=http_guard.DEFAULT_TIMEOUT) as response:
        if response.status_code != 200:
            raise ValueError(f"alternate_http_{response.status_code}")
        raw = http_guard.read_bounded_body(response, max_bytes=4 * 1024 * 1024, secrets=(key,))
    payload = json.loads(raw)
    if payload.get("code") != 0:
        raise ValueError("alternate_service_error_" + str(payload.get("code")))
    return payload


def _items(payload, day, *, closing=False):
    data = payload["data"]
    stamp = datetime.fromtimestamp(data["timestamp"] / 1000, CHINA)
    if stamp.date().isoformat() != day or (closing and stamp.time() < time(15)):
        raise ValueError("alternate_snapshot_outside_requested_session")
    items = data["item"]
    if not items or len({r["thscode"] for r in items}) != len(items):
        raise ValueError("alternate_snapshot_empty_or_duplicate")
    return {r["thscode"]: r for r in items}


def compare_today(settings, day, *, now=None):
    now = now or datetime.now(CHINA)
    if now.date().isoformat() != day or now.time() < time(15):
        return {"status": "current_snapshot_only", "day": day}
    if store.has_partition(settings, "continuity", day):
        return {"status": "already_compared", "day": day}
    key = os.environ.get("HITHINK_FINANCE_API_KEY")
    if not key:
        return {"status": "waiting_for_alternate_credentials", "day": day}
    quotes = {r["index_code"]: r for r in store.read_quotes(settings, day)}
    member_data = {c: read_members(settings, day, c) for c in SAMPLES}
    for c in SAMPLES:
        if (not quotes.get(c, {}).get("all_fields") or not member_data[c] or
                any(datetime.fromisoformat(r["observed_at"]).astimezone(CHINA).date().isoformat() != day
                    for r in member_data[c])):
            return {"status": "waiting_for_primary_snapshot", "day": day}

    with http_guard.new_guarded_session() as session:
        px = _payload(session, key, "prices/snapshot", {"thscodes": ",".join(SAMPLES)})
        alt_quotes = _items(px, day, closing=True)
        if set(alt_quotes) != set(SAMPLES):
            raise ValueError("alternate_unexpected_index_codes")
        member_payloads = {c: _payload(session, key, "constituents/ths-stock-list", {"thscode": c})
                           for c in SAMPLES}
    checks = []
    primary = {}
    for c in SAMPLES:
        members = {r["stock_code"] for r in member_data[c]}
        other = set(_items(member_payloads[c], day))
        q, alt = quotes[c], alt_quotes[c]
        matches = all(alt.get(field) is not None and math.isclose(q[col], alt[field], abs_tol=.005, rel_tol=0)
                      for col, field in (("close", "last_price"), ("pre_close", "prev_price")))
        primary[c] = {"members": sorted(members), "membership_receipts": sorted({r["receipt_id"] for r in member_data[c]}),
                      "close": q["close"], "pre_close": q["pre_close"]}
        checks.append({"trade_date": day, "index_code": c, "matched": matches and members == other,
                       "primary_count": len(members), "alternate_count": len(other)})
    receipt = store.save_raw(settings, "continuity", {"day": day, "codes": SAMPLES}, {
        "primary": primary, "alternate_quotes": px, "alternate_members": member_payloads}, day)
    store.save_partition(settings, "continuity", day, receipt,
                         [c | {"receipt_id": receipt} for c in checks], COLUMNS)
    return {"status": "matched" if all(r["matched"] for r in checks) else "disagreement",
            "day": day, "checks": checks, "receipt_id": receipt}


def continuity_status(settings):
    days = sorted(store.partition_keys(settings, "continuity"))
    ok = []
    for day in days:
        checks = store.rows_for(settings, "continuity", day)
        if {r["index_code"] for r in checks if r["matched"]} == set(SAMPLES):
            ok.append(day)
    return {"compared_days": len(days), "matched_days": len(ok), "required_days": 5,
            "latest_comparison": days[-1] if days else None, "primary": "iFinD"}
