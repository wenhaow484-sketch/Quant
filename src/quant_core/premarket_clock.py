"""Independent clock and source checks for a Shanghai 09:15 pre-open review."""
from datetime import date, datetime, time
import json

from . import after_close_audit, closing_selection, closing_update
from .infra.hashing import fingerprint
from .infra.publication import PublicationReader
from .request_control import BILLING_TIMEZONE
from .stock_pools import MAIN, allowed


def local(value):
    value = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("missing_premarket_timezone")
    return value.astimezone(BILLING_TIMEZONE)


def cutoff(target):
    return datetime.combine(date.fromisoformat(target), time(9, 15), BILLING_TIMEZONE)


def timely(value, target, now):
    return local(value) <= local(now) and local(value) < cutoff(target)


def sessions(settings, now):
    """Previous *due* session from the exchange calendar, not the last available quote."""
    task = closing_update.plan(settings, now=now)
    if not task["dates"] or task["dates"] != sorted(set(task["dates"])):
        raise ValueError("invalid_premarket_calendar")
    previous = task["dates"][-1]
    seed = task["calendars"][previous[:4]]
    refs = {}
    for year in (int(previous[:4]), int(previous[:4])+1):
        days, ref = closing_update._calendar(settings, seed, year, False)
        refs[str(year)] = ref
        dates = [d.date().isoformat() for d in days]
        if dates != sorted(set(dates)) or (year == int(previous[:4]) and previous not in dates):
            raise ValueError("inconsistent_premarket_calendar")
        later = [d for d in dates if d > previous]
        if later:
            return previous, later[0], refs
    raise ValueError("next_session_unverified")


def report_refs(settings):
    result = {}
    for name, folder in (("daily", closing_update.KIND), ("audit", after_close_audit.KIND),
                         ("watch", f"{closing_selection.KIND}/{MAIN}")):
        path = settings.reports / folder / "current.json"
        result[name] = json.loads(path.read_bytes()) if path.is_file() else None
    return result


def market(settings, previous, target, now, reader, refs):
    close = reader.json(refs["daily"])
    report = reader.json(refs["audit"])
    data = close["days"][previous]["data"]
    rows = report["days"][previous]
    start = datetime.combine(date.fromisoformat(previous), time(15, 1), BILLING_TIMEZONE)
    if (close["kind"] != closing_update.KIND or report["kind"] != after_close_audit.KIND
            or previous != report["day"] or previous != close["as_of"]
            or previous != max(close["days"]) or close["dates"] != sorted(close["days"])
            or report["daily_release"] != refs["daily"] or rows["daily"]["ref"] != data
            or not start <= local(close["published_at"]) <= local(report["finished"])
            or not timely(report["finished"], target, now)):
        raise ValueError("unverified_previous_close")
    reader.file(data)
    for domain in ("minute_bars", "opening_auction"):
        if rows.get(domain, {}).get("ref"):
            reader.file(rows[domain]["ref"])
    expected = rows["daily"]["expected"]
    if (type(expected) is not int or expected < 1
            or close["days"][previous]["summary"]["securities"] != expected):
        raise ValueError("incorrect_premarket_roster")
    gates = {k: rows.get(k, {}).get("ok") is True
             for k in ("daily", "opening_auction", "minute_bars", "ths", "lhb")}
    return dict(through=previous, published_at=close["published_at"], checked_at=report["finished"],
                rows=expected, gates=gates, daily=data, strict=all(gates.values())
                and report["admission"]["ready"] is True and report["admission"]["day"] == previous)


def _schedule(settings, date_key, seed, memo):
    year = int(date_key[:4])
    for y in (year, year + 1):
        key = fingerprint(seed), y
        if key not in memo:
            days, _ = closing_update._calendar(settings, seed, y, False)
            memo[key] = [d.date().isoformat() for d in days]
        days = memo[key]
        if days != sorted(set(days)) or (y == year and date_key not in days):
            raise ValueError("invalid_observation_calendar")
        later = next((d for d in days if d > date_key), None)
        if later:
            return later
    raise ValueError("missing_observation_calendar")


def watch(settings, previous, target, now, reader, refs, data):
    """Review legacy signals against the new deadline; never turn them into orders."""
    archive = reader.json(refs["watch"])
    if (archive["kind"] != closing_selection.KIND or archive["pool"] != MAIN
            or archive["as_of"] != previous or previous != max(archive["days"])):
        raise ValueError("stale_observation_list")
    clock, memo = [], {}
    for day, entry in sorted(archive["days"].items()):
        if not entry.get("signal"):
            continue
        ref = entry["signal"]
        item = reader.json(ref)
        following = item["next_session"]
        calendar_day = _schedule(settings, day, item["sources"]["calendar"], memo)
        ready = bool(following == calendar_day and timely(item["sealed_at"], following, now)
                     and local(item["sealed_at"]) >= datetime.combine(
                         date.fromisoformat(day), time(15, 1), BILLING_TIMEZONE))
        if item["signal_date"] != day or item["pool"] != MAIN:
            raise ValueError("observation_scope_mismatch")
        clock.append(dict(day=day, target=following, calendar_day=calendar_day,
                          sealed_at=item["sealed_at"], timely=ready, signal=ref))
    if not clock or clock[-1]["day"] != previous or clock[-1]["target"] != target:
        raise ValueError("observation_calendar_mismatch")
    if item["sources"]["partitions"].get(previous) != data:
        raise ValueError("observation_quote_mismatch")
    ranks = closing_selection.read_ranks(settings, item)
    ranked = ranks["rank"].notna()
    if (len(ranks) != item["rows"] or int(ranked.sum()) != item["ranked"]
            or ranks.security_id.isna().any() or ranks.security_id.duplicated().any()
            or ranks.stock_code.duplicated().any() or not ranks.stock_code.map(lambda c: allowed(c, MAIN)).all()
            or sorted(ranks.loc[ranked, "rank"]) != list(range(1, int(ranked.sum())+1))):
        raise ValueError("invalid_observation_universe")
    reader.file(item["data"])
    frame = closing_update.load_day(settings, previous, reader.json(refs["daily"]))
    if frame.stock_code.duplicated().any():
        raise ValueError("duplicated_prior_quotes")
    subset = frame.set_index("stock_code").reindex(ranks.loc[ranked, "stock_code"])
    for field, expected in (("is_st", False), ("is_suspended", False), ("identity_warning", False),
                            ("units_verified", True), ("entry_candidate", True), ("in_trade_list", True)):
        if not subset[field].eq(expected).fillna(False).all():
            raise ValueError("observation_quote_ineligible")
    return dict(clock=clock, observations=len(clock), timely=sum(v["timely"] for v in clock),
                latest_timely=clock[-1]["timely"], rows=len(ranks), ranked=int(ranked.sum()),
                admitted=False, watch_only=True)


def review(settings, now):
    """Produce version-bound evidence or fail closed; no login or request."""
    now = local(now)
    previous, target, refs = sessions(settings, now)
    source = report_refs(settings)
    reader = PublicationReader(settings)
    daily = market(settings, previous, target, now, reader, source)
    legacy = watch(settings, previous, target, now, reader, source, daily["daily"])
    reader.confirm_unchanged()
    if report_refs(settings) != source:
        raise ValueError("premarket_sources_changed")
    return dict(previous=previous, target=target, deadline=cutoff(target).isoformat(), calendars=refs,
                sources=source, close=daily, legacy=legacy)
