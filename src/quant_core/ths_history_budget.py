"""Bound one history run, in addition to the shared, durable iFinD ledger."""
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta
from time import monotonic

from .ifind_auction_job import CHINA


@dataclass(frozen=True)
class Limits:
    max_calls: int = 160
    max_cells: int = 872_000
    max_basic_cells: int = 200_000
    max_market_cells: int = 672_000
    max_seconds: int = 600

    def validate(self):
        ceilings = asdict(Limits())
        for key, value in asdict(self).items():
            if type(value) is not int or not 1 <= value <= ceilings[key]:
                raise ValueError("invalid_history_" + key)
        return self


class Paused(Exception):
    """Stop before the next request, without losing already published receipts."""


def update_due(now, seconds=0):
    """Reserve minutes 20 through 40 around both scheduled starts, including overnight retries."""
    end = now + timedelta(seconds=seconds)
    for hour in (20, 22):
        first = now.replace(hour=hour, minute=20, second=0, microsecond=0)
        if now < first + timedelta(minutes=21) and end >= first:
            return True
    return False


class HistoryProvider:
    """Only the bounded runner uses this adapter. It does not own credentials or HTTP."""

    def __init__(self, provider, limits, started, day, *, independent=False):
        self.provider = provider
        self.limits = limits.validate()
        self.started, self.day = started, day
        self.independent = independent
        self.wall_deadline = started + timedelta(seconds=limits.max_seconds)
        self.deadline = monotonic() + limits.max_seconds
        self.calls = self.quota_checks = 0
        self.charged = dict(basic=0, market=0)
        self.unknown = 0
        self.windows = {}
        self.overrun = False

    @property
    def client(self):
        return self.provider.client

    def quotes(self, codes, start, end):
        return self.provider.quotes(codes, start, end)

    def quota(self):
        self.quota_checks += 1
        return self.provider.quota()

    def summary(self):
        return dict(limits=asdict(self.limits), calls=self.calls, quota_checks=self.quota_checks,
                    charged_or_reserved=self.charged.copy(), unknown_billing_calls=self.unknown,
                    upper_bound_exceeded=self.overrun, last_preflight=self.windows.copy())

    def check_time(self):
        now = datetime.now(CHINA)
        if now.date() != self.started.date():
            raise Paused("day_changed")
        if now.time() >= time(15) and self.started.time() < time(15):
            raise Paused("new_close_due")
        if self.day == now.date().isoformat() and now.time() < time(20, 30):
            raise Paused("before_evening_close")
        if self.independent and update_due(now):
            raise Paused("scheduled_update_due")
        # The monotonic clock may not include time in suspend on some systems.
        if now < self.started or now >= self.wall_deadline or monotonic() >= self.deadline:
            raise Paused("deadline")

    def check(self, kind, upper):
        self.check_time()
        if self.overrun:
            raise Paused("upper_bound_exceeded")
        if self.calls >= self.limits.max_calls:
            raise Paused("max_calls")
        if sum(self.charged.values()) + upper > self.limits.max_cells:
            raise Paused("max_cells")
        if self.charged[kind] + upper > getattr(self.limits, "max_" + kind + "_cells"):
            raise Paused("max_" + kind + "_cells")

    def reserve(self, kind, upper):
        self.check(kind, upper)
        self.calls += 1
        self.charged[kind] += upper
        self.unknown += 1

    def settle(self, kind, upper, actual):
        self.charged[kind] += actual - upper
        self.unknown -= 1
        self.overrun |= actual > upper

    def cancel_unsent(self, kind, upper):
        self.calls -= 1
        self.settle(kind, upper, 0)
