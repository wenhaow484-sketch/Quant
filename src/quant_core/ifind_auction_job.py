"""Oldest-first, resumable collection of two daily iFinD opening-auction fields."""

import json
import os
import time
import uuid
from datetime import date, datetime, timedelta, timezone

import requests

from .http_guard import HttpGuardError, new_guarded_session, read_bounded_body, validate_https_url
from .infra.artifacts import json_new, utc_now
from .locking import exclusive_file_lock
from .infra.publication import update_pointer, write_object
from .minute_job import frozen_plan
from .minute_source import day_reference
from .opening_auction import KIND, FIELDS, publish_day, raw_pointer, releases, request_body, unpack
from .infra.publication import PublicationReader


START, END = "2021-11-29", "2026-11-27"
CHINA = timezone(timedelta(hours=8))
BASE = "https://quantapi.51ifind.com/api/v1/"
METADATA_BASE = "https://quantapi.51ifind.com/ds_service_basic/api/v1/"
ALLOWED_HOSTS = ("quantapi.51ifind.com",)
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
# Verified for the configured free account. The provider also enforces this limit across its clients.
BASIC_MONTH_CELLS = 600_000
BATCH = 400


class ServiceError(Exception):
    def __init__(self, category, code=None):
        self.category, self.code = category, code
        super().__init__(category)


class Client:
    def __init__(self):
        self.http = new_guarded_session()
        self.token = os.getenv("ifind_api_access_token") or os.getenv("IFIND_API_ACCESS_TOKEN")
        self.refresh = os.getenv("ifind_api_refresh_token") or os.getenv("IFIND_API_REFRESH_TOKEN")
        self.last_call = 0.0

    def _secrets(self):
        return tuple(s for s in (self.token, self.refresh) if s)

    def _decode_json_response(self, response):
        if isinstance(response, requests.Response):
            raw_body = read_bounded_body(response, max_bytes=MAX_RESPONSE_BYTES, secrets=self._secrets())
            return json.loads(raw_body)
        return response.json()

    def post(self, endpoint, headers, body=None):
        url = validate_https_url(BASE + endpoint, allowed_hosts=ALLOWED_HOSTS)
        time.sleep(max(0.0, 0.2 - (time.monotonic() - self.last_call)))
        self.last_call = time.monotonic()
        response = None
        try:
            response = self.http.post(
                url, json=body, headers=headers, allow_redirects=False, timeout=(10, 55), stream=True
            )
            if response.status_code in (401, 403):
                raise ServiceError("authentication", response.status_code)
            if response.status_code == 429:
                raise ServiceError("rate_limit", 429)
            if response.status_code != 200:
                raise ServiceError("network" if 500 <= response.status_code < 600 else "http", response.status_code)
            payload = self._decode_json_response(response)
        except HttpGuardError:
            raise ServiceError("response_guard") from None
        except requests.exceptions.SSLError:
            raise ServiceError("tls") from None
        except requests.RequestException:
            raise ServiceError("network") from None
        except (ValueError, UnicodeError):
            raise ServiceError("invalid_json") from None
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()
        if not isinstance(payload, dict):
            raise ServiceError("invalid_response")
        code = payload.get("errorcode")
        if code not in (None, 0):
            if code in (-1302, -1010):
                raise ServiceError("authentication", code)
            message = str(payload.get("errmsg", "")).lower()
            # iFinD's error dictionary identifies -4318 as exhausted monthly usage.
            if code == -4318 or any(s in message for s in ("月度", "月限", "本月", "monthly", "this month",
                                                            "quota", "流量超", "数据使用量")):
                raise ServiceError("monthly_quota", code)
            raise ServiceError("provider", code)
        return payload

    def get_metadata(self, endpoint, params=None):
        """通过统一限频、域名白名单、禁重定向和响应体上限查询 iFinD 官方元数据。"""
        url = validate_https_url(METADATA_BASE + endpoint, allowed_hosts=ALLOWED_HOSTS)
        if not self.token:
            raise ServiceError("authentication")
        time.sleep(max(0.0, 0.2 - (time.monotonic() - self.last_call)))
        self.last_call = time.monotonic()
        response = None
        try:
            response = self.http.get(
                url,
                params=params,
                headers={"access_token": self.token},
                allow_redirects=False,
                timeout=(8, 25),
                stream=True,
            )
            if response.status_code in (401, 403):
                raise ServiceError("authentication", response.status_code)
            if response.status_code == 429:
                raise ServiceError("rate_limit", 429)
            if response.status_code != 200:
                raise ServiceError("network" if 500 <= response.status_code < 600 else "http", response.status_code)
            payload = self._decode_json_response(response)
        except HttpGuardError:
            raise ServiceError("response_guard") from None
        except requests.exceptions.SSLError:
            raise ServiceError("tls") from None
        except requests.RequestException:
            raise ServiceError("network") from None
        except (ValueError, UnicodeError):
            raise ServiceError("invalid_json") from None
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()
        if not isinstance(payload, dict):
            raise ServiceError("invalid_response")
        return payload

    def request(self, endpoint, body):
        if self.token:
            try:
                return self.post(endpoint, {"access_token": self.token}, body)
            except ServiceError as error:
                if error.category != "authentication":
                    raise
        if not self.refresh:
            raise ServiceError("missing_refresh_credential")
        login = self.post("get_access_token", {"refresh_token": self.refresh})
        self.token = (login.get("data") or {}).get("access_token")
        if not self.token:
            raise ServiceError("authentication")
        return self.post(endpoint, {"access_token": self.token}, body)

    def basic_remaining(self):
        answer = self.request("get_data_volume", {})
        stat = answer["tables"]["BasicDataStat"]
        return max(0, int(stat["limit"]) - int(stat["usage"]))


def job_path(settings, start=START, end=END):
    if date.fromisoformat(start) > date.fromisoformat(end):
        raise ValueError("invalid_auction_job_dates")
    return settings.reports / KIND / "jobs" / (start + "_" + end)


def write_state(folder, phase, **details):
    body = dict(phase=phase, updated_at=utc_now(), pid=os.getpid(), **details)
    update_pointer(folder / "run.json", body)
    return body


def next_month(now):
    following = now.replace(day=28) + timedelta(days=4)
    return following.replace(day=1, hour=0, minute=0, second=2, microsecond=0)


def window_start(today):
    try:
        return today.replace(year=today.year - 5)
    except ValueError:
        return today.replace(year=today.year - 5, day=28)


def cached_batches(settings, reader, day, members):
    root = settings.raw / "ifind" / KIND / day
    refs, seen = [], set()
    for pointer in sorted(root.glob("*.json")):
        ref = json.loads(pointer.read_bytes())
        rec = reader.json(ref)
        body = rec["query"]
        codes = body["codes"].split(",")
        if (rec["endpoint"] != "basic_data_service" or body != request_body(day, codes)
                or pointer != raw_pointer(settings, day, body) or seen.intersection(codes)
                or not set(codes).issubset(members)):
            raise ValueError("auction_receipt_scope_mismatch")
        unpack(rec["result"], codes)
        seen.update(codes)
        refs.append(ref)
    return refs, seen


class Budget:
    def __init__(self, settings, reader, client):
        self.settings, self.reader, self.client = settings, reader, client
        self.month = None
        self.available = 0
        self.used = 0

    def sync(self, now):
        month = now.strftime("%Y-%m")
        if self.month == month:
            return
        self.ledger = self.settings.reports / KIND / "billing" / month
        self.ledger.mkdir(parents=True, exist_ok=True)
        used = 0
        for path in self.ledger.glob("*.json"):
            entry = json.loads(path.read_bytes())
            if entry["state"] == "reserved":
                pointer = self.settings.warehouse / entry["raw_pointer"]
                if pointer.is_file():
                    raw = self.reader.json(json.loads(pointer.read_bytes()))
                    if raw["attempt"] == path.stem:
                        entry.update(state="received", cells=raw["cells"])
                        update_pointer(path, entry)
            used += entry["cells"]
        group_remaining = self.client.basic_remaining()
        self.used = used
        self.available = max(0, min(BASIC_MONTH_CELLS - used, group_remaining))
        self.month = month

    def fetch(self, day, codes):
        body = request_body(day, codes)
        pointer = raw_pointer(self.settings, day, body)
        attempt = uuid.uuid4().hex
        ledger_path = self.ledger / (attempt + ".json")
        charged = len(codes) * len(FIELDS)
        if charged > self.available:
            raise ServiceError("monthly_quota")
        entry = dict(state="reserved", cells=charged,
                     raw_pointer=pointer.relative_to(self.settings.warehouse).as_posix(), started_at=utc_now())
        json_new(ledger_path, entry)
        self.available -= charged
        self.used += charged
        try:
            payload = self.client.request("basic_data_service", body)
        except ServiceError as exc:
            # A transport failure with no receipt may have consumed quota. A business rejection did not return data.
            if exc.category in ("monthly_quota", "rate_limit", "authentication", "provider", "http"):
                entry.update(state="rejected", category=exc.category, code=exc.code, cells=0)
                update_pointer(ledger_path, entry)
                self.available += charged
                self.used -= charged
            raise
        if payload.get("errorcode") != 0:
            raise ServiceError("invalid_response")
        actual = payload.get("dataVol")
        if type(actual) is not int or actual < 0:
            actual = charged
        raw = dict(endpoint="basic_data_service", query=body, received_at=utc_now(), cells=actual,
                   attempt=attempt, result=payload)
        ref = write_object(self.settings, pointer.parent / "receipts", raw)
        unpack(payload, codes)
        json_new(pointer, ref)
        entry.update(state="received", cells=actual)
        update_pointer(ledger_path, entry)
        self.available += charged - actual
        self.used += actual - charged
        return ref


def collect(settings, start, end, *, max_days=None):
    folder = job_path(settings, start, end)
    folder.mkdir(parents=True, exist_ok=True)
    reference, plan = frozen_plan(settings, folder / "universe", start, end, 512)
    days = sorted(plan["days"])
    registered = releases(settings)
    client = Client()
    reader = PublicationReader(settings)
    budget = Budget(settings, reader, client)
    published, expired = 0, []
    try:
        for day in days:
            if day in registered:
                continue
            source = plan["sources"][plan["days"][day]]
            universe = day_reference(settings, day, source)
            codes = set(universe.stock_code)
            refs, done = cached_batches(settings, reader, day, codes)
            pending = sorted(codes-done)
            while pending:
                now = datetime.now(CHINA)
                if date.fromisoformat(day) < window_start(now.date()):
                    expired.append(day)
                    break
                budget.sync(now)
                count = min(BATCH, budget.available // len(FIELDS), len(pending))
                if count < 1:
                    raise ServiceError("monthly_quota")
                write_state(folder, "fetching", day=day, saved=len(codes)-len(pending),
                            expected=len(codes), plan=reference, target_days=len(days))
                ref = budget.fetch(day, pending[:count])
                refs.append(ref)
                pending = pending[count:]
            if pending:
                continue
            publish_day(settings, day, source, universe, sorted(refs, key=lambda r: r["sha256"]))
            published += 1
            if max_days is not None and published >= max_days:
                return write_state(folder, "batch_finished", last_day=day, added=published, target_days=len(days))
        return write_state(folder, "finished_with_gaps" if expired else "finished",
                           target_days=len(days), expired_days=expired, added=published)
    except ServiceError as exc:
        state = dict(day=day, code=exc.code, category=exc.category, target_days=len(days),
                     accounted_cells=budget.used, expired_days=expired)
        if exc.category == "monthly_quota":
            return write_state(folder, "waiting_quota", resume_at=next_month(datetime.now(CHINA)).isoformat(), **state)
        if exc.category in ("network", "rate_limit", "invalid_json"):
            return write_state(folder, "retry_later", **state)
        write_state(folder, "interrupted", **state)
        raise
    finally:
        client.http.close()


def run(settings, start=START, end=END, *, wait=False, max_days=None):
    folder = job_path(settings, start, end)
    folder.mkdir(parents=True, exist_ok=True)
    with exclusive_file_lock(settings.state / (KIND + ".lock")):
        delay = 10
        while True:
            state_file = folder / "run.json"
            previous = json.loads(state_file.read_bytes()) if state_file.exists() else {}
            if previous.get("phase") == "interrupted" and previous.get("code") == -4318:
                rejected_at = datetime.fromisoformat(previous["updated_at"]).astimezone(CHINA)
                previous.update(phase="waiting_quota", category="monthly_quota",
                                resume_at=next_month(rejected_at).isoformat(),
                                updated_at=utc_now(), pid=os.getpid())
                update_pointer(state_file, previous)
            if previous.get("phase") == "waiting_quota":
                seconds = (datetime.fromisoformat(previous["resume_at"])-datetime.now(CHINA)).total_seconds()
                if seconds > 0:
                    if not wait:
                        return previous
                    if previous.get("pid") != os.getpid():
                        update_pointer(state_file, dict(previous, pid=os.getpid(), updated_at=utc_now()))
                    time.sleep(min(60, seconds))
                    continue
            try:
                status = collect(settings, start, end, max_days=max_days)
            except ServiceError:
                raise
            except Exception as exc:
                checkpoint = json.loads(state_file.read_bytes()) if state_file.is_file() else {}
                details = {k: checkpoint[k] for k in ("day", "saved", "expected", "target_days") if k in checkpoint}
                write_state(folder, "interrupted", category=type(exc).__name__, **details)
                raise
            if not wait or status["phase"] not in ("waiting_quota", "retry_later"):
                return status
            if status["phase"] == "retry_later":
                time.sleep(delay)
                delay = min(600, delay * 2)
