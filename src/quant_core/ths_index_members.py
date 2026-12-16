"""Dated iFinD membership and official constituent breadth for THS indices."""

from __future__ import annotations

import math
import re
from datetime import date, datetime, time, timedelta, timezone
from itertools import groupby
from time import sleep


from . import ths_index_store as store
from .ifind_auction_job import ServiceError
from .ths_history_budget import HistoryProvider
from .locking import exclusive_file_lock
from .research_dataset import is_shsz_ashare

CHINA = timezone(timedelta(hours=8))
REPORTS = {"index": "p03473", "block": "p03291"}
COUNTS = {"up_count": "ths_constituent_raise_number_index",
          "down_count": "ths_constituent_fall_number_index",
          "limit_up_count": "ths_constituent_up_number_index"}
MEMBER_COLUMNS = {key: "VARCHAR" for key in (
    "trade_date", "index_code", "membership_kind", "stock_code", "stock_name",
    "observed_at", "evidence_kind", "receipt_id")}
MEMBER_COLUMNS["domestic_a"] = "BOOLEAN"
BREADTH_COLUMNS = {"trade_date": "VARCHAR", "index_code": "VARCHAR",
                   **{field: "INTEGER" for field in COUNTS},
                   "status": "VARCHAR", "observed_at": "VARCHAR", "scope": "VARCHAR",
                   "receipt_id": "VARCHAR"}
CHECK_COLUMNS = {key: "VARCHAR" for key in ("trade_date", "index_code", "status", "receipt_id")}
MEMBERSHIP_HEADROOM_ROWS = 12000  # One whole mainland-equity screen; metered before domestic filtering.


def _stamp():
    return datetime.now(timezone.utc).isoformat()


def _iso(value):
    return date.fromisoformat(str(value).replace("/", "-")).isoformat()


def _domain(kind):
    if kind not in REPORTS:
        raise ValueError("unknown membership kind")
    return f"{kind}_members"


def member_request(index_code, day, kind="index", block_code=None):
    report = REPORTS[kind]
    compact = _iso(day).replace("-", "")
    if kind == "block" and not block_code:
        raise ValueError("official block identifier required")
    params = ({"iv_date": compact, "iv_zsdm": index_code} if kind == "index" else
              {"date": compact, "blockname": block_code, "iv_type": "allcontract"})
    fields = 3 if kind == "index" else 4
    return {"reportname": report, "functionpara": params,
            "outputpara": ",".join(f"{report}_f00{i}" for i in range(1, fields + 1))}


def parse_members(payload, index_code, day, kind, observed_at, receipt_id):
    """Validate the entire unfiltered report before declaring this snapshot usable."""
    day = _iso(day)
    if payload.get("errorcode") != 0:
        raise ValueError("unsuccessful member report")
    report = REPORTS[kind]
    nfields = 3 if kind == "index" else 4
    observed = datetime.fromisoformat(observed_at)
    if observed.tzinfo is None:
        raise ValueError("missing observation timezone")
    observed = observed.astimezone(CHINA)
    evidence = ("observed_after_close" if day == observed.date().isoformat()
                and observed.time() >= time(15) else "historical_lookup")
    seen, result = set(), []
    for part in payload.get("tables") or []:
        table = part["table"]
        columns = [table.get(f"{report}_f00{i}") for i in range(1, nfields + 1)]
        if not all(isinstance(c, list) for c in columns) or len({len(c) for c in columns}) != 1:
            raise ValueError("incomplete membership columns")
        for raw_day, code, name in zip(*columns[:3]):
            if _iso(raw_day) != day or not isinstance(code, str) or code in seen:
                raise ValueError("wrong date or duplicate security in member report")
            if not re.fullmatch(r"[0-9A-Z]{1,18}\.[A-Z]{1,6}", code) or not isinstance(name, str) or not name.strip():
                raise ValueError("missing or invalid membership identity")
            seen.add(code)
            result.append(dict(trade_date=day, index_code=index_code, membership_kind=kind,
                               stock_code=code, stock_name=name, domestic_a=is_shsz_ashare(code),
                               observed_at=observed_at, evidence_kind=evidence, receipt_id=receipt_id))
    if payload.get("dataVol") != len(result) * nfields:
        raise ValueError("member report size mismatch")
    return result


def breadth_request(codes, days):
    return {"codes": ",".join(codes), "startdate": min(days), "enddate": max(days),
            "functionpara": {"Interval": "D", "Days": "Tradedays", "Fill": "Blank"},
            "indipara": [{"indicator": field, "indiparams": []} for field in COUNTS.values()]}


def _count(value):
    if value is None:
        return None
    if type(value) not in (int, float) or not math.isfinite(value) or value != int(value) or value < 0:
        raise ValueError("invalid official constituent count")
    return int(value)


def parse_breadth(payload, expected, observed_at, receipt_id, *, requested_day=None):
    """Return explicit gaps for omitted pairs; a genuine integer zero remains zero."""
    if payload.get("errorcode") not in (0, -4001):
        raise ValueError("unsuccessful breadth response")
    days = {d for _, d in expected}
    codes = {c for c, _ in expected}
    found = {}
    for group in payload.get("tables") or []:
        code, table = group["thscode"], group["table"]
        times = group.get("time", [requested_day] if requested_day else None)
        if code not in codes or not isinstance(times, list):
            raise ValueError("unexpected breadth index")
        if any(not isinstance(table.get(field), list) or len(table[field]) != len(times)
               for field in COUNTS.values()):
            raise ValueError("incomplete breadth columns")
        for i, value in enumerate(times):
            d = _iso(value)
            k = (code, d)
            if d not in days or k in found:
                raise ValueError("unexpected breadth date or duplicate")
            found[k] = {col: _count(table[ind][i]) for col, ind in COUNTS.items()}
    rows = []
    for code, day in sorted(expected):
        values = found.get((code, day), dict.fromkeys(COUNTS))
        status = "verified" if all(n is not None for n in values.values()) else "source_gap"
        if status == "verified" and values["limit_up_count"] > values["up_count"]:
            status = "inconsistent_counts"
        rows.append(dict(trade_date=day, index_code=code, **values, status=status,
                         scope="ifind_index_constituents", observed_at=observed_at, receipt_id=receipt_id))
    return rows


def read_members(settings, day, index_code, kind="index", *, pins=None):
    return store.rows_for(settings, _domain(kind), _iso(day), index_code,pins=pins)


def _breadth_query(settings, start, end, select, args=(), *, pins=None):
    from .datasets.index_source import index_rows
    return index_rows(settings,"breadth",start,end,select,args,pins=pins)


def read_breadth(settings, day, index_code=None, *, pins=None):
    query = "select * from daily" + (" where index_code=?" if index_code else "") + " order by index_code"
    return _breadth_query(settings, _iso(day), _iso(day), query, [index_code] if index_code else [],pins=pins)


def _catalog(settings, priority):
    # Retain retired names and the official mappings captured in older directories.
    # Later directory versions may drop them altogether. Identities are tied to codes.
    by_code = {}
    for row in store.directory_history(settings):
        if row["group"] == "wind":
            continue
        code = row["index_code"]
        if code not in by_code:
            by_code[code] = row | {"first_observed": row["trade_date"]}
            continue
        by_code[code]["first_observed"] = min(row["trade_date"], by_code[code]["first_observed"])
        for field in ("priority", "block_code", "start_date", "end_date"):
            value = row.get(field)
            current = by_code[code].get(field)
            if value is not None and current is not None and value != current:
                raise ValueError("conflicting index identity or lifetime: " + code + " " + field)
            if current is None:
                by_code[code][field] = value
    return {code: row for code, row in by_code.items() if not priority or row.get("priority")}


def _active(row, day):
    since = row.get("start_date") or row["first_observed"]
    return since <= day and (not row.get("end_date") or day < row["end_date"])


def _key(day, code):
    return day + "__" + code


def _status_days(pairs, catalog, selected_day, gap_pairs=()):
    observed = {}
    for day, code in pairs:
        if code in catalog and _active(catalog[code], day):
            observed.setdefault(day, set()).add(code)
    scope_known = len(catalog) == 16 and {row["priority"] for row in catalog.values()} == set(range(1, 17))
    complete = []
    for d, received in observed.items():
        expected = {code for code, row in catalog.items() if _active(row, d)}
        if scope_known and expected and received == expected:
            complete.append(d)
    attempted = set(observed)
    attempted.update(d for d, c in gap_pairs if c in catalog and _active(catalog[c], d))
    return {"latest_observed": max(attempted, default=None), "latest_priority_complete": max(complete, default=None),
            "expected": sum(_active(r, selected_day) for r in catalog.values()),
            "observed": len(observed.get(selected_day, ())), "all_16_registered": scope_known}


def coverage_status(settings, day=None):
    catalog = _catalog(settings, True)
    refs = store._refs(settings, "breadth")
    members, gaps = {}, {}
    last = [r["last_date"] for r in refs]
    for kind in REPORTS:
        domain = _domain(kind)
        members[domain] = [key.split("__", 1) for key in store.partition_keys(settings, domain)]
        gaps[domain] = [key.split("__", 1) for key in store.partition_keys(settings, domain + "_gap")]
        last.extend(d for d, _ in members[domain])
        last.extend(d for d, _ in gaps[domain])
    selected = _iso(day) if day else max(last, default=datetime.now(CHINA).date().isoformat())
    if catalog:
        counts = _breadth_query(settings, "0001-01-01", "9999-12-31",
                                "select trade_date,index_code,status from daily "
                                "where index_code in (select unnest(?))", [list(catalog)])
    else:
        counts = []
    members["breadth"] = [(r["trade_date"], r["index_code"]) for r in counts if r["status"] == "verified"]
    gaps["breadth"] = [(r["trade_date"], r["index_code"]) for r in counts if r["status"] != "verified"]
    return {"as_of": selected, "scope": "screen_priority",
            **{name: _status_days(pairs, catalog, selected, gaps[name]) for name, pairs in members.items()}}


def interval_status(settings, start, end):
    """Count accepted, negative and unrequested index-days against the known directory."""
    days = _range(settings, start, end)
    catalog = _catalog(settings, False)
    priority = {c: r for c, r in catalog.items() if r.get("priority")}

    def totals(by_day, scope):
        expected = {d: sum(_active(r, d) for r in scope.values()) for d in days}
        full = [d for d, count in expected.items() if count and by_day.get(d, (0, 0))[0] == count]
        verified = sum(v for v, _ in by_day.values())
        gaps = sum(g for _, g in by_day.values())
        count = sum(expected.values())
        return dict(expected=count, verified=verified, known_gaps=gaps, unrequested=count-verified-gaps,
                    fully_verified_days=len(full), first_full_date=min(full, default=None),
                    latest_full_date=max(full, default=None))

    result = dict(start=start, end=end, sessions=len(days), known_primary_codes=len(catalog),
                  priority_codes=len(priority), historical_directory_completeness="not_established")
    for kind in REPORTS:
        domain = _domain(kind)
        valid = store.partition_keys(settings, domain)
        gaps = store.partition_keys(settings, domain + "_gap")
        by_day = {}
        for d in days:
            required = {_key(d,c) for c,r in priority.items() if _active(r,d)}
            by_day[d] = len(required & valid), len((required - valid) & gaps)
        result[domain] = totals(by_day, priority)
    codes = list(catalog)
    if codes:
        # Join against the current audited lifetimes as delisting evidence can be added later.
        by_day = _breadth_query(settings, start, end, """
            select trade_date, count(*) filter(where status='verified') as verified,
                   count(*) filter(where status<>'verified') as gaps
            from daily join (select unnest(?) as code, unnest(?) as since, unnest(?) as until_day) s
            on index_code=code and trade_date>=coalesce(since,'0001-01-01')
            and trade_date<coalesce(until_day,'9999-12-31') group by trade_date""",
            [codes, [catalog[c].get("start_date") or catalog[c]["first_observed"] for c in codes],
             [catalog[c].get("end_date") for c in codes]])
    else:
        by_day = []
    result["breadth"] = totals({r["trade_date"]: (r["verified"], r["gaps"]) for r in by_day}, catalog)
    return result


def _range(settings, start, end):
    from .ths_index_job import trading_days
    start, end = _iso(start), _iso(end)
    now = datetime.now(CHINA)
    if start < "2013-01-01" or start > end or end > now.date().isoformat() or (
            end == now.date().isoformat() and now.time() < time(15)):
        raise ValueError("invalid or not-yet-closed index date range")
    return sorted({_iso(d) for d in trading_days(settings, start, end)})


def _pick(catalog, codes):
    if not codes:
        return list(catalog.values())
    requested = set(codes.split(","))
    if requested - catalog.keys():
        raise ValueError("unknown or out-of-scope index codes: " + ",".join(sorted(requested - catalog.keys())))
    return [catalog[code] for code in sorted(requested)]


def _call(settings, provider, upper, endpoint, params, queued):
    from .ths_index_job import budgeted_request

    def fetch():
        # Bounded history stops on a rate limit. Retries must not bypass the
        # shared ledger, the wall clock or this run's business-request cap.
        if isinstance(provider, HistoryProvider):
            return provider.client.request(endpoint, params)
        for delay in (1, 2):
            try:
                return provider.client.request(endpoint, params)
            except ServiceError as exc:
                if exc.category != "rate_limit":
                    raise
                sleep(delay)
        return provider.client.request(endpoint, params)

    try:
        return budgeted_request(settings, provider, "basic", upper, fetch, queued_reserve=queued)
    except ServiceError as e:
        if e.category == "provider" and e.code == -4001:
            return {"errorcode": -4001, "error_source": "provider_error_code", "tables": []}
        raise


def _limited(summary, upper, max_calls, max_cells):
    return ((max_calls is not None and summary["calls"] >= max_calls) or
            (max_cells is not None and summary["billed_cells"] + upper > max_cells))


def _checked_limits(max_calls, max_cells, queued_reserve):
    if any(v is not None and v < 0 for v in (max_calls, max_cells, queued_reserve)):
        raise ValueError("index collection budgets must be non-negative")


def daily_basic_reserve(settings):
    """Estimated next close costs plus room for the largest individual request."""
    reserve = 25000 + len(_catalog(settings, False)) * len(COUNTS)
    # Last observed count estimates the expected cells; the last request must still
    # clear the per-call conservative upper bound. This reserve is additional to 20%.
    for kind, fields in (("index", 3), ("block", 4)):
        refs = store._refs(settings, _domain(kind))
        latest = max((r["last_date"] for r in refs), default=None)
        reserve += sum(r["row_count"] * fields for r in refs if r["last_date"] == latest)
    return reserve + 4 * MEMBERSHIP_HEADROOM_ROWS


def _overnight_reserve(settings, start, end):
    from .ths_index_job import latest_closed_day
    if start == end and end == latest_closed_day(settings):
        return 0
    return daily_basic_reserve(settings)


def _collect_member_day(settings, provider, day, kind, catalog, summary, max_calls, max_cells,
                        queued_reserve, retry_gaps):
    domain = _domain(kind)
    with exclusive_file_lock(settings.state / store.KIND / "locks" / f"{domain}_{day}.lock", timeout=180):
        ready = {r["request_key"] for r in store._refs(settings, domain, day, day)}
        gaps = set() if retry_gaps else {r["request_key"] for r in store._refs(settings, domain + "_gap", day, day)}
        for entry in catalog:
            code = entry["index_code"]
            key = _key(day, code)
            if key in ready or not _active(entry, day):
                continue
            if key in gaps or (kind == "block" and not entry.get("block_code")):
                summary["gaps"] += 1
                continue
            params = member_request(code, day, kind=kind, block_code=entry.get("block_code"))
            upper = MEMBERSHIP_HEADROOM_ROWS * (3 if kind == "index" else 4)
            if _limited(summary, upper, max_calls, max_cells):
                return summary | {"status": "batch_limit", "next_date": day, "next_index": code}
            try:
                payload = _call(settings, provider, upper, "data_pool", params, queued_reserve)
            except ServiceError as exc:
                return summary | {"status": "provider_paused", "reason": exc.category, "code": exc.code,
                                  "next_date": day, "next_index": code, "unconfirmed_request_budget": upper}
            except ValueError as e:
                if str(e).startswith("quota_reserve"):
                    return summary | {"status": "quota_reserve", "next_date": day, "next_index": code,
                                      "quota": str(e)}
                raise
            summary["calls"] += 1
            summary["billed_cells"] += int(payload.get("dataVol", 0))
            observed_at = _stamp()
            receipt = store.save_raw(settings, domain, params, payload, day)
            rows = ([] if payload.get("errorcode") == -4001 else
                    parse_members(payload, code, day, kind, observed_at, receipt))
            if not rows:
                store.save_partition(settings, domain + "_gap", key, receipt,
                                     [dict(trade_date=day, index_code=code,
                                           status="supplier_no_members_returned", receipt_id=receipt)], CHECK_COLUMNS)
                summary["gaps"] += 1
                continue
            store.save_partition(settings, domain, key, receipt, rows, MEMBER_COLUMNS)
            summary["published"] += 1
    return None


def _older_eligible(settings, catalog, domain):
    from .ths_index_job import latest_closed_day, trading_days
    latest = latest_closed_day(settings)
    modern = trading_days(settings, "2020-01-01", latest)
    if domain == "breadth":
        rows = _breadth_query(settings, "2020-01-01", latest,
                              "select index_code,trade_date from daily where status='verified' "
                              "and index_code in (select unnest(?))", [[r["index_code"] for r in catalog]])
        accepted = {_key(r["trade_date"], r["index_code"]) for r in rows}
    else:
        accepted = store.partition_keys(settings, domain)
    eligible = set()
    for row in catalog:
        code = row["index_code"]
        relevant = [d for d in modern if _active(row, d)]
        if relevant and all(_key(d, code) in accepted for d in relevant):
            eligible.add(code)
    return eligible


def run_members(settings, provider, start, end, *, kind="index", max_calls=None, max_cells=None,
                queued_reserve=0, codes=None, retry_gaps=False):
    _checked_limits(max_calls, max_cells, queued_reserve)
    kinds = tuple(REPORTS) if kind == "both" else (kind,)
    days = _range(settings, start, end)
    catalog = sorted(_pick(_catalog(settings, True), codes), key=lambda r: r["priority"])
    if not catalog:
        raise ValueError("priority index directory not published")
    reserve = queued_reserve + _overnight_reserve(settings, start, end)
    summary = dict(status="complete", calls=0, billed_cells=0, published=0, gaps=0)
    earlier = {}
    accepted = {k: store.partition_keys(settings, _domain(k)) for k in kinds}
    for day in reversed(days):
        for k in kinds:
            entries = [r for r in catalog if _active(r, day) and _key(day, r["index_code"]) not in accepted[k]]
            if day < "2020-01-01" and entries:
                if k not in earlier:
                    earlier[k] = _older_eligible(settings, catalog, _domain(k))
                summary.setdefault("phase_blocked", {})[k] = sorted({r["index_code"] for r in catalog} - earlier[k])
                entries = [r for r in entries if r["index_code"] in earlier[k]]
            if entries:
                stopped = _collect_member_day(settings, provider, day, k, entries, summary,
                                              max_calls, max_cells, reserve, retry_gaps)
                if stopped:
                    return stopped | {"next_kind": k}
    if any(summary.get("phase_blocked", {}).values()):
        summary["status"] = "modern_coverage_required"
    elif summary["gaps"]:
        summary["status"] = "source_gaps"
    return summary


def _breadth_tasks(pending, crosscheck, sessions):
    from .ths_index_job import _spans

    # The independent basic-data function takes the date per indicator. Retry only
    # the exact missing index-days and retain the previous report in the receipt.
    for day, evidence in sorted(crosscheck.items(), reverse=True):
        codes = sorted(evidence)
        for offset in range(0, len(codes), 64):
            chunk = codes[offset:offset + 64]
            yield chunk, [day], {(c, day) for c in chunk}, {c: evidence[c] for c in chunk}
    # date_sequence bills the full codes x trading sessions rectangle.
    # Split at every covered session and only combine identical missing spans.
    by_span = {}
    for code, wanted in sorted(pending.items()):
        for span in _spans(sessions, wanted):
            by_span.setdefault(tuple(span), []).append(code)
    for span, codes in sorted(by_span.items(), reverse=True):
        for offset in range(0, len(codes), 64):
            chunk = codes[offset:offset + 64]
            yield chunk, list(span), {(c, d) for c in chunk for d in span}, {}


def _collect_breadth_month(settings, provider, session_days, catalog, summary, max_calls, max_cells,
                           queued_reserve, retry_gaps, *, recheck_only=False):
    # The daily job only contends with the same month's collection.
    key_month = session_days[0][:7]
    with exclusive_file_lock(settings.state / store.KIND / "locks" / f"breadth_{key_month}.lock", timeout=180):
        prev = _breadth_query(settings, session_days[0], session_days[-1],
                              "select index_code,trade_date,status,receipt_id from daily")
        known = {(r["index_code"], r["trade_date"]): r for r in prev}
        pending, crosscheck = {}, {}
        for code, row in catalog.items():
            for day in session_days:
                if not _active(row, day):
                    continue
                recorded = known.get((code, day))
                if recorded and recorded["status"] == "verified":
                    continue
                if recheck_only:
                    # One independent endpoint per source gap. Never charge an
                    # unrequested, contradictory, or previously rechecked cell.
                    if recorded and recorded["status"] == "source_gap":
                        crosscheck.setdefault(day, {})[code] = recorded["receipt_id"]
                    elif recorded:
                        summary["gaps"] += 1
                    else:
                        summary["unrequested"] = summary.get("unrequested", 0) + 1
                    continue
                if not recorded:
                    pending.setdefault(code, set()).add(day)
                elif retry_gaps:
                    crosscheck.setdefault(day, {})[code] = recorded["receipt_id"]
                else:
                    summary["gaps"] += 1
        for chunk, full, expected, earlier in _breadth_tasks(pending, crosscheck, session_days):
            if earlier:
                endpoint = "basic_data_service"
                params = {"codes": ",".join(chunk), "indipara": [
                    {"indicator": f, "indiparams": [full[0]]} for f in COUNTS.values()]}
            else:
                endpoint, params = "date_sequence", breadth_request(chunk, full)
            upper = len(chunk) * len(full) * len(COUNTS)
            if _limited(summary, upper, max_calls, max_cells):
                return summary | {"status": "batch_limit", "next_month": session_days[0][:7]}
            try:
                payload = _call(settings, provider, upper, endpoint, params, queued_reserve)
            except ServiceError as exc:
                return summary | {"status": "provider_paused", "reason": exc.category, "code": exc.code,
                                  "next_month": key_month, "unconfirmed_request_budget": upper}
            except ValueError as e:
                if str(e).startswith("quota_reserve"):
                    return summary | {"status": "quota_reserve", "next_month": key_month, "quota": str(e)}
                raise
            summary["calls"] += 1
            summary["billed_cells"] += int(payload.get("dataVol", 0))
            stamp = _stamp()
            provenance = {"endpoint": endpoint, "request": params, "previous_receipts": earlier}
            receipt = store.save_raw(settings, "breadth", provenance, payload, full[-1])
            universe = {(c, d) for c in chunk for d in full}
            parsed = parse_breadth(payload, universe, stamp, receipt,
                                   requested_day=full[0] if earlier else None)
            rows = [r for r in parsed if (r["index_code"], r["trade_date"]) in expected]
            if earlier:
                for row in rows:
                    if row["status"] == "source_gap":
                        row["status"] = "rechecked_source_gap"
            key = f"{full[0]}_{full[-1]}_{receipt}"
            store.save_partition(settings, "breadth", key, receipt, rows, BREADTH_COLUMNS)
            summary["published"] += sum(r["status"] == "verified" for r in rows)
            summary["gaps"] += sum(r["status"] != "verified" for r in rows)
    return None


def run_breadth(settings, provider, start, end, *, max_calls=None, max_cells=None, queued_reserve=0,
                codes=None, retry_gaps=False, recheck_only=False):
    _checked_limits(max_calls, max_cells, queued_reserve)
    if recheck_only and retry_gaps:
        raise ValueError("incompatible_breadth_retry_modes")
    days = _range(settings, start, end)
    catalog = {r["index_code"]: r for r in _pick(_catalog(settings, False), codes)}
    if not catalog:
        raise ValueError("index directory not published")
    if start == end:
        snapshot = store.published_directory(settings, end)
        if snapshot and snapshot[0]["trade_date"] == end:
            current = {r["index_code"] for r in snapshot if r["group"] != "wind"}
            catalog = {c: r for c, r in catalog.items() if c in current}
    reserve = queued_reserve + _overnight_reserve(settings, start, end)
    summary = dict(status="complete", calls=0, billed_cells=0, published=0, gaps=0)
    older = None
    for month, group in groupby(reversed(days), key=lambda d: d[:7]):
        active = catalog
        if month < "2020-01":
            if older is None:
                eligible = _older_eligible(settings, list(catalog.values()), "breadth")
                older = {c: r for c, r in catalog.items() if c in eligible}
                summary["phase_blocked"] = sorted(c for c in catalog.keys() - eligible
                                                  if any(d < "2020-01-01" and _active(catalog[c], d) for d in days))
            active = older
        if active:
            stopped = _collect_breadth_month(settings, provider, sorted(group), active, summary,
                                             max_calls, max_cells, reserve, retry_gaps, recheck_only=recheck_only)
            if stopped:
                return stopped
    if summary.get("phase_blocked"):
        summary["status"] = "modern_coverage_required"
    elif summary.get("unrequested"):
        summary["status"] = "published_with_gaps"
    elif summary["gaps"]:
        summary["status"] = "source_gaps"
    return summary


def add_commands(subparsers):
    for name in ("members", "breadth"):
        command = subparsers.add_parser(name)
        command.add_argument("--start", required=True)
        command.add_argument("--end", required=True)
        command.add_argument("--codes", help="comma-separated official .TI codes")
        command.add_argument("--max-calls", type=int)
        command.add_argument("--max-cells", type=int)
        command.add_argument("--queued-reserve", type=int, default=0)
        command.add_argument("--retry-gaps", action="store_true")
        command.add_argument("--write", action="store_true", required=True)
        if name == "members":
            command.add_argument("--kind", choices=("index", "block", "both"), default="index",
                                 help="both archives dated index and board lists together, newest dates first")
    status = subparsers.add_parser("members-status")
    status.add_argument("--day")
    status.add_argument("--start")
    status.add_argument("--end")


def run_command(args, settings):
    from .ths_index_provider import ThsIndexProvider
    name = getattr(args, "command", None) or getattr(args, "action", None)
    if name == "members-status":
        if args.start or args.end:
            if not (args.start and args.end) or args.day:
                raise ValueError("select either --day or both --start and --end")
            return interval_status(settings, args.start, args.end)
        return coverage_status(settings, args.day)
    if not args.write or name not in ("members", "breadth"):
        raise ValueError("index collection requires --write")
    provider = ThsIndexProvider()
    try:
        options = {k: getattr(args, k) for k in ("max_calls", "max_cells", "queued_reserve", "codes", "retry_gaps")}
        if name == "members":
            return run_members(settings, provider, args.start, args.end, kind=args.kind, **options)
        return run_breadth(settings, provider, args.start, args.end, **options)
    finally:
        provider.close()
