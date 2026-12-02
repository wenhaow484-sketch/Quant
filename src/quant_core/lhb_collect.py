"""Frozen stock universes, day receipts, split-response checks, and resumable history capture."""

from __future__ import annotations

from collections import Counter
from contextlib import ExitStack
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import time

import duckdb
import pandas as pd

from .bulk_month import fingerprint
from .lake import utc_now
from .lhb_source import (
    BATCH_SIZE,
    DETAIL,
    FIELDS,
    KIND,
    LIST,
    LhbProvider,
    get_receipt,
    parameters,
    read_frame,
    request_folder,
)
from .locking import exclusive_file_lock
from .market_factor_store import update_pointer, write_object
from .minute_source import build_plan as daily_plan, day_reference
from .opening_auction import catalog as auction_catalog
from .provider import ProviderError
from .published_experiments import PublicationReader
from .request_control import BILLING_TIMEZONE, FUND_MODULE, RequestController
from .research_dataset import is_shsz_ashare

START, END = "2020-01-02", "2026-11-30"
PILOT_DAYS = (START, "2023-01-04", "2024-10-08", "2025-01-02", END)
RATE = {"client_daily_limit", "client_cooldown", "client_rate_limit", "rate_limit"}
RETRY = {"network_or_timeout", "server_error", "response_size_limit", "incomplete_lhb_business_response"}
REPORT = "split-check-v1"


def folder(settings):
    return settings.reports / KIND


def published_universes(settings, first, last):
    days = {}
    with auction_catalog(settings) as db:
        rows = db.execute(
            """select trade_date::varchar, manifest_path, manifest_sha256, expected
            from auction_partitions where trade_date between ? and ? order by 1""",
            [first, last],
        ).fetchall()
        limit = db.execute("select max(trade_date) from auction_partitions").fetchall()[0][0]
    for day, location, digest, n in rows:
        days[day] = dict(kind="auction", ref=dict(path=location, sha256=digest), expected=n)
    if limit is None or last > limit.isoformat():
        after = first if limit is None else max(first, (limit + timedelta(days=1)).isoformat())
        for day, source in daily_plan(settings, after, last)["days"].items():
            days[day] = dict(kind="daily", source=source)
    return days


def plan(settings, first=START, last=END, *, write=False):
    first, last = date.fromisoformat(first).isoformat(), date.fromisoformat(last).isoformat()
    if first < START or last < first:
        raise ValueError("invalid_lhb_period")
    root = folder(settings) / "plans"
    path = root / (first + "_" + last + ".json")
    reader = PublicationReader(settings)
    if path.is_file():
        return reader.json(json.loads(path.read_bytes()))
    days = {}
    live_first = first
    canonical = root / (START + "_" + END + ".json")
    if canonical.is_file() and first <= END:
        frozen = reader.json(json.loads(canonical.read_bytes()))
        days = {d: source for d, source in frozen["days"].items() if first <= d <= last}
        live_first = (date.fromisoformat(END) + timedelta(days=1)).isoformat()
    if live_first <= last:
        days.update(published_universes(settings, live_first, last))
    if not days:
        raise ValueError("no_frozen_lhb_sessions")
    if (first, last) == (START, END) and len(days) != 1674:
        raise ValueError("opening_auction_calendar_changed")
    doc = dict(first=first, last=last, days=days)
    if write:
        ref = write_object(settings, path.parent / "objects", doc)
        update_pointer(path, ref)
    return doc


def universe(settings, db, day, source):
    if source["kind"] == "daily":
        data = day_reference(settings, day, source["source"])
        data.loc[data.identity_warning, "security_id"] = None
        return dict(zip(data.stock_code, data.security_id.where(data.security_id.notna(), None)))
    reader = PublicationReader(settings)
    m = reader.json(source["ref"])
    if m["trade_date"] != day or m["expected"] != source["expected"]:
        raise ValueError("lhb_frozen_auction_date_mismatch")
    p = reader.file(m["data"])
    rows = db.execute(
        """select stock_code,security_id from read_parquet(?,hive_partitioning=false)
                         where trade_date=? order by stock_code""",
        [str(p), day],
    ).fetchall()
    if (
        len(rows) != source["expected"]
        or len(dict(rows)) != len(rows)
        or any(not is_shsz_ashare(r[0]) for r in rows)
    ):
        raise ValueError("lhb_universe_mismatch")
    return dict(rows)


class Collector:
    def __init__(self, settings, stack, *, wait=True):
        self.settings = settings
        self.stack = stack
        self.provider = None
        self.wait = wait
        self.control = RequestController(settings)
        self.root = folder(settings)
        self.hold_path = self.root / "supplier_limit.json"
        self.hold_until = 0.0
        if self.hold_path.is_file():
            self.hold_until = json.loads(self.hold_path.read_bytes())["retry_at"]
        elif (self.root / "attempts.jsonl").is_file():
            # Earlier runs recorded a rejection before a separate cooldown pointer existed.
            with (self.root / "attempts.jsonl").open(encoding="utf-8") as recorded:
                for line in recorded:
                    event = json.loads(line)
                    if event.get("category") == "supplier_daily_limit":
                        self.remember_daily_limit(
                            datetime.fromisoformat(event["at"]), event.get("business_error")
                        )

    def remember_daily_limit(self, at, diagnostic):
        local = at.astimezone(BILLING_TIMEZONE)
        reset = (local + timedelta(days=1)).replace(hour=0, minute=0, second=2, microsecond=0)
        self.hold_until = reset.timestamp()
        self.control.note_account_day_limit(at.timestamp())
        update_pointer(
            self.hold_path,
            dict(
                rejected_at=at.isoformat(),
                retry_at=self.hold_until,
                retry_local=reset.isoformat(),
                business_error=diagnostic,
            ),
        )

    def await_supplier(self, day):
        if self.hold_until <= time.time():
            return
        update_pointer(
            self.root / "run.json",
            dict(
                phase="quota_wait",
                day=day,
                category="supplier_daily_limit",
                retry_at=self.hold_until,
                updated_at=utc_now(),
            ),
        )
        if not self.wait:
            raise ProviderError("supplier_daily_limit")
        while self.hold_until > time.time():
            time.sleep(max(0.0, min(60.0, self.hold_until - time.time())))

    def event(self, **values):
        entry = dict(at=utc_now(), **values)
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / "attempts.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def get(self, method, day, symbols=None, *, refresh=False):
        if not refresh:
            try:
                return get_receipt(self.settings, method, day, symbols)
            except FileNotFoundError as exc:
                if str(exc) != "lhb_raw_missing":
                    raise
        tries = 0
        renewed_session = False
        while True:
            self.await_supplier(day)
            try:
                if self.provider is None:
                    self.provider = self.stack.enter_context(LhbProvider(self.settings))
                return get_receipt(
                    self.settings, method, day, symbols, provider=self.provider, refresh=refresh
                )
            except ProviderError as err:
                module = FUND_MODULE if self.provider is not None else "other"
                self.event(
                    method=method,
                    day=day,
                    category=err.category,
                    module=module,
                    attempt=tries + 1,
                    symbols=symbols,
                    business_error=getattr(self.provider, "business_error", None),
                    metrics=self.provider.last_metrics if self.provider else {},
                )
                if err.category == "supplier_daily_limit":
                    self.remember_daily_limit(
                        datetime.now(BILLING_TIMEZONE), getattr(self.provider, "business_error", None)
                    )
                    self.stack.close()
                    self.provider = None
                    continue
                if err.category == "authentication" and self.provider is not None and not renewed_session:
                    self.stack.close()
                    self.provider = None
                    renewed_session = True
                    continue
                if err.category in RATE:
                    until = self.control.next_retry_at(err.category, module) + 1
                    update_pointer(
                        self.root / "run.json",
                        dict(
                            phase="quota_wait",
                            day=day,
                            category=err.category,
                            retry_at=until,
                            updated_at=utc_now(),
                        ),
                    )
                    if not self.wait:
                        raise
                    if err.category == "client_daily_limit":
                        self.stack.close()
                        self.provider = None
                    while time.time() < until:
                        time.sleep(max(0, min(30, until - time.time())))
                    continue
                if err.category in RETRY and tries < 2:
                    tries += 1
                    time.sleep(2**tries)
                    continue
                raise


def row_counts(frame, symbols):
    filtered = frame[frame.symbol.isin(symbols)]
    return Counter(
        tuple(
            None if pd.isna(v) else str(v) if c in ("date", "start_date", "end_date") else v
            for c, v in zip(filtered.columns, row)
        )
        for row in filtered.itertuples(index=False, name=None)
    )


def run_pilot(settings, collect, frozen):
    days = {}
    with duckdb.connect(config={"threads": 1}) as db:
        for day in PILOT_DAYS:
            codes = sorted(universe(settings, db, day, frozen["days"][day]))
            result = {}
            for method in FIELDS:
                ref, rec = collect.get(method, day)
                full = read_frame(settings, rec, db)
                expected = row_counts(full, codes)
                split, parts = Counter(), []
                for i in range(0, len(codes), BATCH_SIZE):
                    sub, srec = collect.get(method, day, codes[i : i + BATCH_SIZE])
                    parts.append(sub)
                    split.update(row_counts(read_frame(settings, srec, db), codes))
                result[method] = dict(
                    full=ref,
                    splits=parts,
                    raw_rows=len(full),
                    scoped=sum(expected.values()),
                    wire_bytes=rec["wire_bytes"],
                    missing_from_full=sum((split - expected).values()),
                    missing_from_splits=sum((expected - split).values()),
                )
                if expected != split or not expected:
                    raise ValueError("lhb_full_split_difference:" + day + ":" + method)
                if day == "2025-01-02":
                    sample = full[full.symbol.eq("001314.SZ")]
                    if method == LIST and not {"G0007", "T0020"} <= set(sample.type):
                        raise ValueError("lhb_two_reasons_missing")
                    if method == DETAIL:
                        seats = sample[
                            sample.type.eq("T0020") & sample.side.eq("sell") & sample.agency.eq("机构专用")
                        ]
                        if not {1, 4} <= set(pd.to_numeric(seats["rank"])):
                            raise ValueError("lhb_same_name_seats_missing")
                if day == "2023-01-04" and method == LIST:
                    old = full[full.symbol.eq("002411.SZ") & full.type.eq("G0C15")]
                    if not (
                        (old.start_date.astype(str) == "20221230") & (old.end_date.astype(str) == "20230104")
                    ).any():
                        raise ValueError("lhb_cross_year_window_missing")
            days[day] = result
            print("pilot", day, {k: v["scoped"] for k, v in result.items()}, flush=True)
    report = dict(
        rule=REPORT,
        verified_at=utc_now(),
        days=days,
        batch_size=BATCH_SIZE,
        projected_wire_bytes=round(
            len(frozen["days"])
            * sum(v["wire_bytes"] for pair in days.values() for v in pair.values())
            / len(days)
        ),
    )
    ref = write_object(settings, folder(settings) / "pilots", report)
    update_pointer(folder(settings) / "pilot.json", ref)
    return report


def verified_pilot(settings):
    ref = json.loads((folder(settings) / "pilot.json").read_bytes())
    proof = PublicationReader(settings).json(ref)
    if proof["rule"] != REPORT or set(proof["days"]) != set(PILOT_DAYS):
        raise ValueError("lhb_pilot_not_verified")
    return ref


def capture_day(settings, collect, day, *, refresh=False):
    captures = {}
    for method in FIELDS:
        ref, _ = collect.get(method, day, refresh=refresh)
        captures[method] = ref
    return captures


def collect_history(settings, frozen, collector, *, refresh=False):
    pilot_ref = verified_pilot(settings)
    months = sorted({day[:7] for day in frozen["days"]}, reverse=True)
    for month in months:
        receipts = {}
        for day in sorted((d for d in frozen["days"] if d.startswith(month)), reverse=True):
            update_pointer(
                folder(settings) / "run.json", dict(phase="collecting", day=day, updated_at=utc_now())
            )
            receipts[day] = capture_day(settings, collector, day, refresh=refresh)
        record = dict(
            month=month,
            pilot=pilot_ref,
            days={d: dict(universe=frozen["days"][d], receipts=r) for d, r in sorted(receipts.items())},
        )
        ref = write_object(settings, folder(settings) / "captures" / month, record)
        path = capture_index(settings, frozen) / (month + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        update_pointer(path, ref)
        yield month, ref


def session(settings):
    return exclusive_file_lock(settings.state / (KIND + ".lock"))


def capture_index(settings, frozen):
    return folder(settings) / "jobs" / (frozen["first"] + "_" + frozen["last"]) / "months"


def available_captures(settings, frozen):
    """Publish verified day pairs already on disk, including interrupted months and pilot days."""
    pilot = verified_pilot(settings)
    for month in sorted({d[:7] for d in frozen["days"]}, reverse=True):
        entry = capture_index(settings, frozen) / (month + ".json")
        if entry.is_file():
            yield month, json.loads(entry.read_bytes())
            continue
        days = {}
        for day, source in frozen["days"].items():
            if day[:7] != month:
                continue
            pointers = {m: request_folder(settings, m, parameters(m, day)) / "latest.json" for m in FIELDS}
            if all(p.is_file() for p in pointers.values()):
                days[day] = dict(
                    universe=source, receipts={m: json.loads(p.read_bytes()) for m, p in pointers.items()}
                )
        if days:
            yield (
                month,
                write_object(
                    settings, folder(settings) / "captures" / month, dict(month=month, pilot=pilot, days=days)
                ),
            )
