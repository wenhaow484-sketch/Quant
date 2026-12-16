"""Collect the completed session's opening auction using the regular iFinD data account."""
from collections import Counter
from datetime import datetime, time
import json

import pandas as pd

from .infra.hashing import fingerprint
from .closing_update import plan as closing_plan
from . import opening_auction as auction
from .ifind_auction_job import BATCH, Budget, CHINA, Client, ServiceError
from .infra.artifacts import utc_now
from .locking import exclusive_file_lock
from .infra.publication import update_pointer, write_object
from .minute_source import build_plan, day_reference
from .opening_auction import KIND, SCHEMA, observation, read_auction, register_partitions, releases, stage_partition
from .infra.publication import PublicationReader


FIRST = "2026-12-01"
HF, SNAP = "high_frequency", "snap_shot"
BASIC = "basic_data_service"
SUCCESS = {"traded", "no_trade"}
TERMINAL = SUCCESS | {"suspended_missing_auction", "identity_unverified"}


def request_body(channel, day, codes):
    if channel == BASIC:
        return auction.request_body(day, codes)
    common = dict(codes=",".join(codes), indicators="volume,amount")
    if channel == HF:
        stamp = day + " 09:30:00"
        return dict(**common, starttime=stamp, endtime=stamp,
                    functionpara={"Interval": "1", "CPS": "no", "Fill": "Original"})
    if channel == SNAP:
        return dict(**common, starttime=day + " 09:29:00", endtime=day + " 09:29:59")
    raise ValueError("unknown_after_close_channel")


def decode(channel, day, codes, response):
    tables = response.get("tables")
    if response.get("errorcode") != 0 or not isinstance(tables, list):
        raise ValueError("invalid_after_close_response")
    wanted, rows = set(codes), {}
    for block in tables:
        code = block["thscode"]
        if code not in wanted or code in rows:
            raise ValueError("unexpected_auction_security")
        if block.get("time") in (None, []) and not block.get("table"):
            # The provider can represent a suspended security by a lone thscode.
            rows[code] = None
            continue
        times, fields = block["time"], block["table"]
        if not isinstance(times, list) or any(not isinstance(fields.get(k), list) or
                len(fields[k]) != len(times) for k in ("volume", "amount")):
            raise ValueError("invalid_auction_time_series")
        stamps = [datetime.fromisoformat(t) for t in times]
        if len(stamps) != len(set(stamps)) or any(
                t.date().isoformat() != day or t.tzinfo is not None or
                (t.time() != time(9, 30) if channel == HF else not time(9, 29) <= t.time() < time(9, 30))
                for t in stamps):
            raise ValueError("unexpected_auction_timestamp")
        rows[code] = None
        if stamps:
            last = max(range(len(stamps)), key=stamps.__getitem__)
            rows[code] = (fields["volume"][last], fields["amount"][last])
    return rows


def packet(settings, reader, client, channel, day, codes, attempt, today):
    body = request_body(channel, day, codes)
    root = settings.raw / "ifind" / KIND / "after_close" / day / channel
    pointer = root / (fingerprint([attempt, body]) + ".json")
    if pointer.exists():
        ref = json.loads(pointer.read_bytes())
        raw = reader.json(ref)
        if (raw["query"] != body or raw["endpoint"] != channel or raw["provider"] != "iFinD"):
            raise ValueError("after_close_receipt_mismatch")
        values = decode(channel, day, codes, raw["response"])
        if raw["checked_on"] == today or any(v and None not in v for v in values.values()):
            return values, ref, raw
    answer = client.request(channel, body)
    values = decode(channel, day, codes, answer)
    raw = dict(provider="iFinD", endpoint=channel, query=body, checked_on=today,
               received_at=utc_now(), response={k: answer[k] for k in
               ("errorcode", "tables", "datatype", "perf", "dataVol") if k in answer})
    ref = write_object(settings, root / "receipts", raw)
    update_pointer(pointer, ref)
    return values, ref, raw


def dedicated_packet(settings, reader, client, day, codes):
    from .ths_index_job import budgeted_request
    from .ths_index_members import daily_basic_reserve
    from .ths_index_provider import ThsIndexProvider

    body = auction.request_body(day, codes)
    pointer = auction.raw_pointer(settings, day, body)
    with exclusive_file_lock(settings.state / (KIND + ".lock"), timeout=5):
        if pointer.exists():
            ref = json.loads(pointer.read_bytes())
        else:
            budget = Budget(settings, reader, client)
            budget.sync(datetime.now(CHINA))
            ref = budgeted_request(settings, ThsIndexProvider(client), "basic", len(codes) * len(auction.FIELDS),
                                   lambda: budget.fetch(day, codes), queued_reserve=daily_basic_reserve(settings))
        raw = reader.json(ref)
    if raw["endpoint"] != BASIC or raw["query"] != body:
        raise ValueError("auction_dedicated_request_mismatch")
    for block in raw["result"].get("tables", []):
        if block.get("time") and [t[:10] for t in block["time"]] != [day]:
            raise ValueError("auction_dedicated_day_mismatch")
    return auction.unpack(raw["result"], codes), ref, raw


def collect_day(settings, client, day, source, today, previous=None, *, dedicated=False):
    reader = PublicationReader(settings)
    universe = day_reference(settings, day, source)
    roster = {r.stock_code: r for r in universe.itertuples(index=False)}
    previous_version = None
    rows, refs = {}, {}
    cells = Counter()
    if previous:
        manifest = reader.json(previous["ref"])
        if manifest["daily_source"] != source:
            raise ValueError("after_close_recheck_daily_source_changed")
        previous_version = previous["version"]
        prior = read_auction(settings, previous["ref"], None, len(roster))
        if {r["stock_code"] for r in prior} != set(roster):
            raise ValueError("after_close_recheck_roster_changed")
        rows = {r["stock_code"]: r for r in prior}
        refs = {r["sha256"]: r for r in manifest["raw"]}
    attempt = "recheck" if previous else "initial"
    pending = sorted(c for c in roster if c not in rows or rows[c]["status"] not in TERMINAL)
    channels = [(HF, 160), (SNAP, 60)]
    if dedicated:
        channels.append((BASIC, BATCH))
    failures, prior_receipts = {}, {}
    for channel, size in channels:
        for i in range(0, len(pending), size):
            group = pending[i:i + size]
            try:
                if channel == BASIC:
                    values, ref, raw = dedicated_packet(settings, reader, client, day, group)
                else:
                    values, ref, raw = packet(settings, reader, client, channel, day, group, attempt, today)
            except ServiceError as error:
                write_object(settings, settings.reports / KIND / "after_close" / "attempts" / day,
                             dict(channel=channel, query=request_body(channel, day, group),
                                  category=error.category, code=error.code, occurred_at=utc_now()))
                failures[channel] = error.category
                if channel in (HF, SNAP) and (channel == HF or dedicated) and error.category == "monthly_quota":
                    break
                if channel == BASIC and all(c in rows for c in pending):
                    break
                raise
            except (ValueError, RuntimeError) as error:
                if channel != BASIC or not all(c in rows for c in pending):
                    raise
                failures[channel] = "quota_reserve" if str(error).startswith("quota_reserve:") else type(error).__name__
                break
            refs[ref["sha256"]] = ref
            cells[channel] += raw["cells"] if channel == BASIC else raw["response"]["dataVol"]
            for code in group:
                member = roster[code]
                price, vol, cash, basis, status = observation(member, values.get(code))
                if member.is_suspended and status in {"missing_security", "missing_value"}:
                    status = "suspended_missing_auction"
                if member.identity_warning:
                    status = "identity_unverified"
                if (channel == BASIC and rows.get(code, {}).get("status") == "daily_price_conflict"
                        and rows[code].get("source_channel") in (HF, SNAP)):
                    # A rounded amount can differ. A contradictory share count stays unresolved.
                    digest = rows[code]["raw_sha256"]
                    if digest not in prior_receipts:
                        original = reader.json(refs[digest])
                        prior_receipts[digest] = decode(original["endpoint"], day,
                            original["query"]["codes"].split(","), original["response"])
                    if vol != prior_receipts[digest][code][0]:
                        continue
                if channel != HF and status not in SUCCESS and code in rows:
                    # Both originals are in the manifest. Retain the primary failure reason.
                    continue
                ok = status in SUCCESS
                rows[code] = dict(trade_date=day, stock_code=code,
                                  security_id=None if member.identity_warning or pd.isna(member.security_id) else str(member.security_id),
                                  auction_price=str(price) if ok and price is not None else None,
                                  auction_volume_shares=vol if ok else None,
                                  auction_amount_cny=str(cash) if ok else None, price_basis=basis if ok else None,
                                  status=status, source="iFinD", source_channel=channel,
                                  amount_basis="provider_reported" if ok else None, received_at=raw["received_at"],
                                  provider_available_at=None, raw_sha256=ref["sha256"])
        pending = [c for c in pending if c not in rows or rows[c]["status"] not in TERMINAL]
    if not any(r["status"] in SUCCESS for r in rows.values()) and any(not r.is_suspended for r in roster.values()):
        raise ValueError("no_usable_auction_for_session")
    receipts = sorted(refs.values(), key=lambda r: r["sha256"])
    if set(rows) != set(roster):
        raise ValueError("auction_channels_incomplete")
    version = fingerprint(dict(contract="ifind_after_close_v2", day=day, daily=source,
                               raw=receipts, attempt=attempt, parent=previous_version, failures=failures))
    frame = pd.DataFrame([rows[c] for c in sorted(rows)], dtype=object)
    frame["version"] = version
    frame["auction_volume_shares"] = pd.array(frame.auction_volume_shares, dtype="Int64")
    schema = dict(SCHEMA, source_channel="VARCHAR", amount_basis="VARCHAR")
    ref, report = stage_partition(settings, day, source, receipts, version, frame, schema, set(roster),
                                  after_close_attempt=attempt, checked_on=today, open_gaps=len(pending),
                                  batch_cells=dict(cells), channel_failures=failures)
    register_partitions(settings, [(ref, report, previous_version)])
    return dict(day=day, coverage=report["coverage"], batch_cells=dict(cells), gaps=len(pending), manifest=ref)


def run(settings, *, now=None):
    now = now or datetime.now(CHINA)
    today = now.astimezone(CHINA).date().isoformat()
    reader = PublicationReader(settings)
    with exclusive_file_lock(settings.state / "auction_after_close.lock"):
        task = closing_plan(settings, now=now)
        registered = releases(settings)
        dates = [d for d in task["dates"] if d >= FIRST]
        new = [d for d in dates if d not in registered and d not in task["new"]]
        waiting = [d for d in dates if d not in registered and d in task["new"]]
        retries = []
        for day in dates:
            entry = registered.get(day)
            if entry and entry["flagged"]:
                m = reader.json(entry["ref"])
                if m.get("open_gaps") and (m.get("after_close_attempt") == "initial" or m["checked_on"] < today):
                    retries.append(day)
        client = Client()
        client.http.trust_env = False
        try:
            published, failures = [], {}
            for day in sorted(new, reverse=True) + retries:
                previous = registered.get(day)
                try:
                    src = (reader.json(previous["ref"])["daily_source"] if previous else
                           build_plan(settings, day, day)["days"][day])
                    published.append(collect_day(settings, client, day, src, today, previous, dedicated=True))
                except (OSError, KeyError, RuntimeError, ValueError, ServiceError) as exc:
                    failures[day] = getattr(exc, "category", type(exc).__name__)
        finally:
            client.http.close()
    return dict(closed_through=task["through"], published=published, waiting_for_daily=waiting, failures=failures)
