"""Small, serial iFinD transport. Authentication may refresh on quota preflight only."""

from datetime import datetime, time, timedelta
from time import monotonic

from .ifind_auction_job import CHINA, Client, ServiceError
from .notice_evidence_scope import CAP, ENDPOINT, query, require
from .ths_history_budget import update_due

LIMIT = 1_000_000
# Local margin per short, single-code query. The supplier debited one unit per notice in the pilot.
NOTICE_ALLOWANCE = 1000
MAX_SECONDS = 300


def now():
    return datetime.now(CHINA)


def integer(value):
    require(
        type(value) is int
        or (type(value) is float and value.is_integer() and abs(value) < 2**53)
        or (type(value) is str and value.isascii() and value.isdigit()),
        "quota_type",
    )
    return int(value)


def quota(response, previous, *, replay_legacy=False):
    require(type(response.get("errorcode")) is int and response["errorcode"] == 0, "quota_response")
    entry = response["tables"]["noticeData"]
    used, limit = integer(entry["usage"]), integer(entry["limit"])
    require(0 <= used <= limit and limit > 0 and 0 <= previous < CAP, "quota_values")
    # Hold back the entire local ledger even if supplier metering already includes it.
    effective = min(limit, LIMIT)
    margin = 1 if replay_legacy else NOTICE_ALLOWANCE
    available = effective - used - previous * margin
    require(available - margin >= (effective + 4) // 5, "quota_reserve")
    return dict(
        usage=used,
        limit=limit,
        local_prior_attempts=previous,
        conservative_remaining=available,
        reserved_calls=1,
        unit="calls" if replay_legacy else "notices",
        source="get_data_volume.noticeData",
        **({} if replay_legacy else {"reserved_notices": margin}),
    )


class Window:
    def __init__(self, max_calls):
        self.started = now()
        self.stop = monotonic() + MAX_SECONDS
        self.calls = 0
        self.http = 0
        self.max_calls = max_calls

    def check(self):
        current = now()
        if (
            current < self.started
            or current.date() != self.started.date()
            or self.started.time() < time(15) <= current.time()
            or time(14, 58, 30) <= current.time() < time(15)
            or current - self.started >= timedelta(seconds=MAX_SECONDS)
            or monotonic() >= self.stop
            or update_due(current, seconds=90)
        ):
            raise ServiceError("closing_or_deadline")

    def reserve(self, endpoint):
        self.check()
        if (
            endpoint not in ("get_access_token", "get_data_volume", ENDPOINT)
            or self.http >= 4 * self.max_calls
        ):
            raise ServiceError("http_cap")
        if endpoint == ENDPOINT:
            if self.calls >= self.max_calls:
                raise ServiceError("call_cap")
            self.calls += 1
        self.http += 1


class OneShot(Client):
    def __init__(self, window):
        super().__init__()
        self.window = window
        self.capturing = False
        self.response = None
        self.sent: set[int] = set()

    def post(self, endpoint, headers, body=None):
        if endpoint == ENDPOINT:
            require(
                self.capturing and body == query(self.active_index) and self.active_index not in self.sent,
                "unbound_or_repeated_business_query",
            )
            self.sent.add(self.active_index)
        self.window.reserve(endpoint)
        return super().post(endpoint, headers, body)

    def _decode_json_response(self, response):
        payload = super()._decode_json_response(response)
        if self.capturing:
            self.response = payload
        return payload

    def preflight(self):
        return self.request("get_data_volume", {})

    def once(self, index):
        if not self.token:
            raise ServiceError("authentication")
        self.active_index = index
        self.response = None
        self.capturing = True
        try:
            # Client.request can retry an authentication failure. The business call must never retry.
            return self.post(ENDPOINT, {"access_token": self.token}, query(index))
        except ServiceError:
            if isinstance(self.response, dict):
                return self.response
            raise
        finally:
            self.response = None
            self.capturing = False

    def close(self):
        self.http.close()
