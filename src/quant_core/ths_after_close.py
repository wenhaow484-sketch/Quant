"""Coordinate the post-close index stages without coupling CLI scripts."""
from datetime import time

from . import ths_index_continuity as alternate, ths_index_job as quotes
from . import ths_index_members as members, ths_index_store as store
from .infra.locking import exclusive_file_lock


def run(settings, provider, day, now, queued_market=0, queued_basic=0):
    if day != now.date().isoformat() or now.time() < time(20, 30):
        return {"day": day, "status": "outside_current_postclose"}
    return collect_closed_day(settings, provider, day, now, queued_market, queued_basic)


def collect_closed_day(settings, provider, day, now, queued_market=0, queued_basic=0, *, retry=False):
    if day > now.date().isoformat() or (day == now.date().isoformat() and now.time() < time(20, 30)):
        return {"day": day, "status": "outside_current_postclose"}
    if not quotes.trading_days(settings, day, day):
        return {"day": day, "status": "exchange_closed"}
    result = {"day": day, "stages": {}}

    def attempt(stage, action):
        try:
            value = action()
        except Exception as exc:
            # Transport exceptions may contain request objects. Only expose sanitized diagnostic fields.
            value = {"status": "error", "type": type(exc).__name__}
            if isinstance(exc, ValueError) and str(exc).startswith("quota_reserve:"):
                value.update(status="quota_reserve", reason=str(exc))
            if hasattr(exc, "code"):
                value["code"] = exc.code
        result["stages"][stage] = value
        return value

    with exclusive_file_lock(settings.state / "ths_indices_after_close.lock"):
        if not store.has_partition(settings, "directory", day):
            attempt("directory", lambda: quotes.discover(settings, provider, day, queued_reserve=queued_basic))
        if not store.has_partition(settings, "directory", day):
            return result | {"status": "daily_directory_missing"}
        attempt("quotes", lambda: quotes.sync(settings, provider, day, day, queued_reserve=queued_market,
                                               retry_missing=retry))
        attempt("index_members", lambda: members.run_members(settings, provider, day, day, queued_reserve=queued_basic,
                                                              retry_gaps=retry))
        attempt("breadth", lambda: members.run_breadth(settings, provider, day, day, queued_reserve=queued_basic,
                                                      retry_gaps=retry))
        attempt("block_members", lambda: members.run_members(settings, provider, day, day, kind="block",
                                                              queued_reserve=queued_basic, retry_gaps=retry))
        if day == now.date().isoformat():
            attempt("alternate_check", lambda: alternate.compare_today(settings, day))
        current = {r["index_code"] for r in store.published_directory(settings, day) if r["group"] != "wind"
                   and (not r["start_date"] or r["start_date"] <= day) and (not r["end_date"] or r["end_date"] > day)}
        prices = {r["index_code"] for r in store.read_quotes(settings, day) if r["all_fields"]}
        counts = {r["index_code"] for r in members.read_breadth(settings, day) if r["status"] == "verified"}
        coverage = members.coverage_status(settings, day)
        result["missing_quotes"] = sorted(current - prices)
        result["missing_breadth"] = sorted(current - counts)
        result["member_checks"] = {k: coverage[k] for k in ("index_members", "block_members")}
        done = (bool(current) and not result["missing_quotes"] and not result["missing_breadth"] and
                all(v["all_16_registered"] and v["observed"] == v["expected"]
                    for v in result["member_checks"].values()))
        # Optional wind indices have a separate status and never hold up the primary lists.
        if done:
            attempt("wind_quotes", lambda: quotes.sync(settings, provider, day, day, wind=True,
                                                       queued_reserve=queued_market))
    return result | {"status": "daily_verified" if done else "daily_gaps"}
