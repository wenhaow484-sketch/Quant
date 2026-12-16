"""A conservative, read-only precheck for the four small premarket transfers."""

from contextlib import nullcontext
from dataclasses import asdict, replace

import duckdb

from .infra.database import catalog_connection
from .minute_evidence import read_ledger_lock
from .request_control import METERED_REQUESTS, RequestController, load_request_policy

MAX_RESPONSE = 4 * 1024**2
MAX_REQUEST = 64 * 1024
CLOSE_RESERVE = 512 * 1024**2
MAX_TRANSFERS = 4
REFUSALS = (
    "premarket_account_hold",
    "premarket_module_hold",
    "premarket_rate_hold",
    "premarket_cooldown",
    "premarket_quota_unavailable",
    "premarket_quota_policy_changed",
)


def policy(settings):
    base = load_request_policy(settings)
    return replace(base, response_cap_bytes=min(MAX_RESPONSE, base.response_cap_bytes))


def spec(limited):
    return dict(
        policy=asdict(limited),
        max_request=MAX_REQUEST,
        close_reserve=CLOSE_RESERVE,
        max_transfers=MAX_TRANSFERS,
    )


def _read(control, day, now, locked):
    path = control.path
    lock = control.settings.state / "api_control.lock"
    if not path.exists():
        if path.with_suffix(".duckdb.wal").exists():
            raise ValueError("incomplete_quota_ledger")
        return (0, 0, 0, 0, 0, 0), (0, 0, 0)
    scope = nullcontext() if locked else read_ledger_lock(lock)
    with scope, catalog_connection(path, read_only=True, timeout=3.0) as db:
        totals = db.execute(
            f"""
          with ledger as (
              select *, case when finished then response_bytes else reserved_bytes end as billed,
                    module in ('other','unclassified') as applies
              from ({METERED_REQUESTS})
          )
          select coalesce(sum(billed) filter(where day=?),0),
                 count(*) filter(where day=? and applies),
                 coalesce(sum(request_bytes) filter(where day=? and applies),0),
                 coalesce(sum(billed) filter(where day=? and applies),0),
                 count(*) filter(where started_at>?), count(*) filter(where started_at>? and applies)
          from ledger""",
            [day] * 4 + [now - 60] * 2,
        ).fetchone()
        timers = tuple(
            control._state(db, k) for k in ("account_day_blocked_until", "cooldown_until", "next_slot")
        )
    return totals, timers


def check(settings, day, now, expected, *, locked=False):
    """No ledger creation, debit or release. The normal per-transfer checks remain authoritative."""
    try:
        limited = policy(settings)
        if spec(limited) != expected:
            return dict(permitted=False, reason="premarket_quota_policy_changed")
        control = RequestController(settings, policy=limited)
        at = now.timestamp()
        totals, timers = _read(control, day, at, locked)
        if any(type(n) is not int or n < 0 for n in totals):
            raise ValueError("invalid_quota_totals")
    except (OSError, ValueError, TypeError, KeyError, duckdb.Error):
        return dict(permitted=False, reason="premarket_quota_unavailable")
    used, count, sent, body, rolling, other = totals
    blocked, cooldown, next_slot = timers
    needed = MAX_TRANSFERS * (limited.response_cap_bytes + 1)
    free = control.account_policy.daily_budget_bytes - used - CLOSE_RESERVE
    available = (
        limited.daily_budget_bytes
        - control.charge("other", count, sent, body)
        - limited.external_reserve_bytes
    )
    charge = MAX_TRANSFERS * control.charge("other", 1, MAX_REQUEST, limited.response_cap_bytes + 1)
    reason = None
    if blocked > at or free < needed:
        reason = "premarket_account_hold"
    elif available < charge:
        reason = "premarket_module_hold"
    elif cooldown > at:
        reason = "premarket_cooldown"
    elif (
        rolling + MAX_TRANSFERS > control.account_policy.requests_per_minute
        or other + MAX_TRANSFERS > limited.requests_per_minute
        or next_slot > at + 1
    ):
        reason = "premarket_rate_hold"
    return dict(
        checked_at=now.isoformat(),
        permitted=reason is None,
        reason=reason,
        free_after_close_reserve=free,
        required_account_bytes=needed,
        required_module_bytes=charge,
        module_free_after_reserve=available,
        response_cap_bytes=limited.response_cap_bytes,
        close_reserve_bytes=CLOSE_RESERVE,
    )
