"""Plan and checkpoint historical index quotes against the project's exchange calendar."""
from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from itertools import groupby

from . import ths_index_store as store
from .locking import exclusive_file_lock
from .infra.publication import update_pointer
from .ths_history_budget import HistoryProvider, Paused

CHINA = timezone(timedelta(hours=8))
MODERN_START = "2020-01-01"
MIN_DATE = "2013-01-01"
MAX_ROWS_PER_REQUEST = 12000
ATTEMPT_COLUMNS = {"trade_date": "VARCHAR", "index_code": "VARCHAR", "from_date": "VARCHAR",
                   "expected": "INTEGER", "observed": "INTEGER", "complete": "INTEGER",
                   "rejected": "INTEGER", "rejection_reasons": "VARCHAR"}


def _iso(value):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("index_date_must_be_iso")
    return value


def trading_days(settings, start, end):
    from .workbench_calendar_coverage import _read_published_dates, _source_version
    if _iso(start) > _iso(end):
        raise ValueError("index_bad_date_range")
    days = []
    for year in range(int(start[:4]), int(end[:4]) + 1):
        dates = _read_published_dates(settings, year, "calendar", _source_version(settings, year))
        days.extend(d for d in dates if start <= d <= end)
    return days


def latest_closed_day(settings, now=None):
    now = (now or datetime.now(CHINA)).astimezone(CHINA)
    hi = now.date() if now.hour >= 15 else now.date() - timedelta(days=1)
    return trading_days(settings, (hi - timedelta(days=30)).isoformat(), hi.isoformat())[-1]


def lookback_sessions(settings, day):
    year = int(_iso(day)[:4])
    calendar = trading_days(settings, f"{year-1}-12-01", day)
    return lookback_from_dates(day,calendar)


def lookback_from_dates(day, calendar):
    year = int(_iso(day)[:4])
    calendar = [d for d in calendar if f"{year-1}-12-01"<=d<=day]
    if not calendar or calendar[-1] != day:
        return None, None, None
    prev_year = [d for d in calendar if int(d[:4]) < year]
    return (calendar[-2] if len(calendar) >= 2 else None, calendar[-11] if len(calendar) >= 11 else None,
            prev_year[-1] if prev_year else None)


def budgeted_request(settings, provider, kind, upper_bound, call, queued_reserve=0):
    """Serialize our adapters, accounting conservatively while supplier metering catches up."""
    if kind not in {"basic", "market"} or upper_bound < 0 or queued_reserve < 0:
        raise ValueError("invalid index budget")
    folder = settings.state / store.KIND
    history = isinstance(provider, HistoryProvider)
    with exclusive_file_lock(folder / "ifind_request.lock", timeout=180):
        if history:
            provider.check(kind, upper_bound)
        current = provider.quota()[kind]
        today = datetime.now(CHINA).date()
        week = (today - timedelta(days=today.weekday())).isoformat()
        path = folder / "ifind_budget.json"
        ledger = json.loads(path.read_bytes()) if path.exists() else {}
        if ledger.get("week") != week:
            ledger = {"week": week}
        remaining = min(int(current["remaining"]), ledger.get(kind, int(current["remaining"])))
        reserve = math.ceil(int(current["limit"]) * 0.2) + queued_reserve
        if history:
            provider.windows[kind] = dict(week=week, limit=current["limit"], live=current["remaining"],
                                          remaining=remaining, reserve=reserve, queued_reserve=queued_reserve,
                                          upper_bound=upper_bound)
        if remaining - upper_bound < reserve:
            raise ValueError(f"quota_reserve:{kind}:{remaining}:{reserve}:{upper_bound}")
        if history:
            # Quota lookup may itself have crossed the deadline or midnight.
            provider.reserve(kind, upper_bound)
        ledger[kind] = remaining - upper_bound
        update_pointer(path, ledger)  # A crashed request may already have been billed.
        if history:
            try:
                provider.check_time()
            except Paused:
                # Suspended during the ledger write. No business request was sent.
                ledger[kind] = remaining
                update_pointer(path, ledger)
                provider.cancel_unsent(kind, upper_bound)
                raise
        response = call()
        raw = response if isinstance(response, dict) else None
        if isinstance(response, tuple):
            raw = next((item for item in response if isinstance(item, dict) and "dataVol" in item), None)
        if raw is not None and raw.get("dataVol") is not None:
            if history and type(raw["dataVol"]) is not int:
                raise ValueError("invalid_ifind_billing")
            spent = int(raw["dataVol"])
            if spent < 0:
                raise ValueError("invalid_ifind_billing")
            ledger[kind] = remaining - spent
            update_pointer(path, ledger)
            if history:
                provider.settle(kind, upper_bound, spent)
        return response


def discover(settings, provider, day, queued_reserve=0):
    day = _iso(day)
    if day > latest_closed_day(settings) or not trading_days(settings, day, day):
        raise ValueError("index_directory_requires_closed_session")
    rows, raw = budgeted_request(settings, provider, "basic", 25000, lambda: provider.directory(day),
                                 queued_reserve)
    receipt = store.save_raw(settings, "directory", {"day": day}, raw, day)
    if not rows or len({(r["index_code"], r["group"], r.get("block_code")) for r in rows}) != len(rows):
        raise ValueError("index_directory_empty_or_duplicate")
    data = [{k: (day if k == "trade_date" else r.get(k)) for k in store.DIRECTORY_COLUMNS} for r in rows]
    if any(not (r["index_code"] and r["name"] and r["scope"]) for r in data):
        raise ValueError("index_directory_identity_missing")
    store.save_partition(settings, "directory", day, receipt, data, store.DIRECTORY_COLUMNS)
    return {"day": day, "unique_codes": len({r["index_code"] for r in data}), "rows": len(data),
            "scopes": sorted({r["scope"] for r in data}), "receipt_id": receipt}


def discover_anchors(settings, provider, start, end, progress=None, queued_reserve=0):
    if _iso(start) < MIN_DATE or _iso(end) > latest_closed_day(settings) or start > end:
        raise ValueError("index_directory_requires_closed_sessions_2013_or_later")
    days = trading_days(settings, start, end)
    anchors = {days[-1]} if days else set()
    for _, trading_year in groupby(days, key=lambda d: d[:4]):
        sessions = list(trading_year)
        anchors.update((sessions[0], sessions[-1]))
    known = store.partition_keys(settings, "directory")
    fetched = []
    for day in sorted(anchors - known, reverse=True):
        item = discover(settings, provider, day, queued_reserve=queued_reserve + 25000)
        fetched.append(day)
        if progress:
            progress(item)
    return {"anchor_dates": sorted(anchors), "downloaded": fetched, "scope": "first_and_last_session_per_year"}


def _universe(settings, wind, codes=(), *, day=None):
    rows = store.published_directory(settings, day) if day else store.directory_history(settings)
    selected = {c.upper() for c in codes}
    result = {}
    # A resolved code can appear in several board lists; ranking membership is kept separately.
    for row in rows:
        code = row["index_code"]
        if (row["group"] == "wind") != wind or (selected and code not in selected):
            continue
        if code not in result:
            result[code] = row.copy()
            result[code]["first_observed"] = row["trade_date"]
        else:
            result[code]["first_observed"] = min(result[code]["first_observed"], row["trade_date"])
            for k in ("start_date", "end_date"):
                left, right = result[code][k], row[k]
                if left and right and left != right:
                    raise ValueError("conflicting_index_lifetime:" + code)
                result[code][k] = left or right
    if selected - result.keys():
        raise ValueError("unresolved_index_codes:" + ",".join(sorted(selected - result.keys())))
    return result


def _active(row, day):
    earliest = row.get("start_date") or row["first_observed"]
    return day >= earliest and (not row["end_date"] or day < row["end_date"])


def plan(settings, start, end, *, wind=False, codes=()):
    dates = trading_days(settings, start, end)
    universe = _universe(settings, wind, codes, day=start if start == end else None)
    cells = sum(sum(_active(row, day) for day in dates) for row in universe.values()) * len(store.QUOTE_FIELDS)
    return {"start": start, "end": end, "sessions": len(dates), "resolved_codes": len(universe),
            "quote_cells_before_checkpoint_dedup": cells, "budget_basis": "recorded catalogue x eligible sessions x 7",
            "lookback_billed_separately": True, "coverage_scope": "resolved_directory_only"}


def coverage(settings, start, end, *, wind=False, codes=()):
    dates = trading_days(settings, start, end)
    universe = _universe(settings, wind, codes, day=start if start == end else None)
    counts = {r["index_code"]: r for r in store.interval_counts(settings, start, end)}
    details = []
    for code, lifetime in universe.items():
        wanted = sum(_active(lifetime, d) for d in dates)
        row = counts.get(code, {})
        observed, full = row.get("observed", 0), row.get("complete", 0)
        details.append(dict(index_code=code, expected=wanted, complete=full,
                            partial=observed-full, missing=wanted-observed))
    return {"interval":[start,end],"sessions":len(dates),"codes":len(universe),
            "total":{k: sum(r[k] for r in details) for k in ("expected","complete","partial","missing")},
            "absent_fields_in_returned_rows":{
                k: sum(counts[c]["absent_" + k] for c in universe if c in counts)
                for k in store.QUOTE_FIELDS},
            "gaps":[r for r in details if r["partial"] or r["missing"]],
            "scope":"union_of_published_dated_directories_known_lifetimes"}


def _receipt_key(codes, start, end):
    digest = hashlib.sha256(",".join(codes).encode("ascii")).hexdigest()[:24]
    return f"{start}:{end}:{digest}"


def _verify_row(row):
    for field in store.QUOTE_FIELDS:
        val = row.get(field)
        if val is not None and (not math.isfinite(val) or val < 0):
            raise ValueError("invalid_index_quote_value")
    if any(row.get(k) == 0 for k in ("pre_close", "open", "high", "low", "close")):
        raise ValueError("index_price_zero")
    if row.get("high") and row.get("low") and row["high"] < row["low"]:
        raise ValueError("invalid_index_high_low")
    prices = [row[k] for k in ("open", "close") if row.get(k) is not None]
    if prices and ((row.get("high") and row["high"] < max(prices)) or
                   (row.get("low") and row["low"] > min(prices))):
        raise ValueError("index_price_outside_daily_range")
    return {k:row.get(k) for k in store.QUOTE_COLUMNS} | {
        "all_fields": all(row.get(k) is not None for k in store.QUOTE_FIELDS)}


def _spans(dates, missing):
    for needed, run in groupby(dates, key=missing.__contains__):
        if needed:
            yield list(run)


def _attempted(settings, dates):
    grouped = defaultdict(list)
    refs = store._refs(settings, "quote_checks")
    paths = store._paths(settings, [r for r in refs if r["last_date"] >= dates[0]])
    if not paths:
        return grouped
    import duckdb
    with duckdb.connect() as db:
        spans = db.execute("select index_code,from_date,trade_date from read_parquet(?) "
                           "where from_date<=? and trade_date>=?", [paths, dates[-1], dates[0]]).fetchall()
    for code, first, last in spans:
        grouped[code].append((first, last))
    return grouped


def _tasks(settings, universe, dates, retry_missing, *, price_gaps_only=False, absent_only=False):
    if price_gaps_only:
        covered = store.verified_price_pairs(settings, dates[0], dates[-1])
    else:
        covered = store.quote_pairs(settings, dates[0], dates[-1], complete_only=not absent_only)
    seen = {} if retry_missing else _attempted(settings, dates)
    grouped = defaultdict(list)
    for code, row in sorted(universe.items()):
        missing = {d for d in dates if _active(row, d) and (code, d) not in covered}
        for lo, hi in seen.get(code, ()):
            missing = {d for d in missing if not lo <= d <= hi}
        for span in _spans(dates, missing):
            # A single-session HQ lookup can return a fresh two-price observation
            # where a longer interval omitted the day. Use it for bounded repairs.
            if price_gaps_only and len(span) <= 7:
                for day in span:
                    grouped[(day,)].append(code)
            else:
                grouped[tuple(span)].append(code)
    for span, codes in sorted(grouped.items(), reverse=True):
        size = min(80, max(1, MAX_ROWS_PER_REQUEST // len(span)))
        for offset in range(0, len(codes), size):
            yield list(span), codes[offset:offset + size]


def _accept_batch(settings, provider, codes, dates, reserve):
    from .ths_index_provider import quote_rows
    start, end = dates[0], dates[-1]
    upper = 7 * len(codes) * len(dates)
    from .ifind_auction_job import ServiceError
    def request():
        try:
            return provider.quotes(codes, start, end)
        except ServiceError as exc:
            if exc.category == "provider" and exc.code == -4001:
                return {"errorcode": exc.code, "tables": [], "reason": "provider_no_data"}
            raise
    raw = budgeted_request(settings, provider, "market", upper, request, reserve)
    receipt = store.save_raw(settings, "quotes", {"codes": codes, "start": start, "end": end}, raw, end)
    wanted, observed = set(dates), set()
    rows, rejected = [], defaultdict(list)
    supplied = [] if raw.get("errorcode") == -4001 else quote_rows(raw, codes, start, end)
    for row in supplied:
        pair = row["index_code"], row["trade_date"]
        if pair in observed or pair[0] not in codes or pair[1] not in wanted:
            raise ValueError("index_quote_unexpected_key")
        observed.add(pair)
        try:
            item = _verify_row(row)
        except ValueError as exc:
            rejected[pair[0]].append((pair[1], str(exc)))
            continue
        if item["close"] is not None:
            rows.append(item)
    key = _receipt_key(codes, start, end)
    if rows:
        store.save_partition(settings, "quotes", key, receipt, rows, store.QUOTE_COLUMNS)
    stats = {c:dict(index_code=c, trade_date=end, from_date=start, expected=len(dates),
                    rejected=len(rejected[c]), rejection_reasons=json.dumps(rejected[c]),
                    observed=0, complete=0) for c in codes}
    for r in rows:
        stats[r["index_code"]]["observed"] += 1
        stats[r["index_code"]]["complete"] += int(r["all_fields"])
    store.save_partition(settings, "quote_checks", key, receipt, list(stats.values()), ATTEMPT_COLUMNS)
    return {"start": start, "end": end, "codes": len(codes), "rows": len(rows),
            "missing_or_partial": len(dates) * len(codes) - sum(r["all_fields"] for r in rows),
            "dataVol": raw.get("dataVol"), "receipt_id": receipt}


def _modern_eligible(settings, universe, through):
    days = trading_days(settings, MODERN_START, through)
    if not days:
        return {}
    valid = store.verified_price_pairs(settings, days[0], days[-1])
    return {code: row for code,row in universe.items()
            if any(_active(row, d) for d in days) and all(
                (code,d) in valid for d in days if _active(row, d))}


def sync(settings, provider, start, end, *, wind=False, codes=(), max_requests=None,
         retry_missing=False, price_gaps_only=False, queued_reserve=0, progress=None, phase_through=None):
    if _iso(start) < MIN_DATE or _iso(end) > latest_closed_day(settings) or start > end:
        raise ValueError("index_sync_requires_closed_sessions_2013_or_later")
    if max_requests is not None and max_requests < 1:
        raise ValueError("invalid_index_request_limit")
    retry_missing = retry_missing or price_gaps_only
    universe = _universe(settings, wind, codes, day=start if start == end else None)
    if not universe:
        raise ValueError("no_published_index_directory")
    if start != end:
        # Historical jobs also protect the next daily close for the whole current catalogue.
        queued_reserve += len({r["index_code"] for r in store.published_directory(settings)}) * len(store.QUOTE_FIELDS)
    session_dates = trading_days(settings, start, end)
    if not session_dates:
        return {"status":"no_exchange_session", "requests":0}
    history = isinstance(provider, HistoryProvider)
    # Keep the two historical phases disjoint. In particular, December 2019
    # must never sneak past the per-index modern gate as a lookback anchor.
    warmup = [] if history else trading_days(settings, f"{int(session_dates[0][:4])-1}-12-01", session_dates[0])
    anchors = warmup[:-1][-10:]
    prev_year = [d for d in warmup if d[:4] < session_dates[0][:4]]
    if prev_year:
        anchors.append(prev_year[-1])
    # Group non-contiguous anchors separately (never accidentally request months of unused quotes).
    requested = set(anchors) | set(session_dates)
    floor = min(requested)
    all_dates = trading_days(settings, floor, end)
    runs = [list(v) for (keep, _),v in groupby(all_dates, key=lambda d:(d in requested,d[:4])) if keep]
    result = {"status": "processed", "requests": 0, "rows_received": 0, "missing_or_partial_received": 0,
              "interval": [start,end], "codes":len(universe), "historical_gate_blocked": []}
    older = None
    for dates in reversed(runs):
        targets = universe
        if start < MODERN_START and dates[-1] < MODERN_START:
            if older is None:
                through = phase_through or latest_closed_day(settings)
                older = _modern_eligible(settings, universe, through)
                applicable = {c for c, row in universe.items() if any(_active(row, d) for d in session_dates)}
                result["historical_gate_blocked"] = sorted(applicable - older.keys())
                result["historical_gate_eligible"] = sorted(applicable & older.keys())
                result["historical_gate"] = "every_modern_active_session_has_verified_pre_close_and_ohlc"
            targets = older
        for span, batch in _tasks(settings, targets, dates, retry_missing, price_gaps_only=price_gaps_only,
                                  absent_only=history):
            if max_requests is not None and result["requests"] >= max_requests:
                return result | {"status": "checkpoint"}
            try:
                # A second worker can use the provider between batches. Recheck
                # identical requests here before either worker consumes quota.
                with exclusive_file_lock(settings.state / store.KIND / "quote_batch.lock", timeout=180):
                    key = _receipt_key(batch, span[0], span[-1])
                    if not retry_missing and store.has_partition(settings, "quote_checks", key):
                        continue
                    if history and store._quote_query(settings, span[0], span[-1],
                            "select 1 from quotes where index_code in (select unnest(?)) limit 1", [batch]):
                        continue
                    item = _accept_batch(settings, provider, batch, span, queued_reserve)
            except ValueError as exc:
                if str(exc).startswith("quota_reserve:"):
                    return result | {"status":"quota_reserve","quota":str(exc)}
                raise
            result["requests"] += 1
            result["rows_received"] += item["rows"]
            result["missing_or_partial_received"] += item["missing_or_partial"]
            if progress:
                progress(item)
    verified = coverage(settings, start, end, wind=wind, codes=codes)
    result["readback"] = verified["total"]
    result["fields_missing_on_returned_dates"] = verified["absent_fields_in_returned_rows"]
    if verified["total"]["missing"] or verified["total"]["partial"]:
        result["status"] = "published_with_gaps"
    return result
