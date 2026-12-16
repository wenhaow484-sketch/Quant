"""先注册，再复核候选全集。只做试验准备，无订单、收益计算、交易接口或调度。"""
from datetime import datetime
import json
from pathlib import Path
import re

import pandas as pd

from . import (
    after_close_audit, closing_update, premarket_clock as clock, premarket_execution,
    premarket_execution_types, premarket_ranks as rank, research_dataset, stock_pools,
)
from .infra.artifacts import utc_now
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader, update_pointer, write_object
from .quality_reviews import _verified_copy
from .request_control import BILLING_TIMEZONE

KIND = "premarket_study_v1"
FLAGS = dict(research_ready=False, executable=False, prospective=False, performance_evaluated=False)


def _implementation():
    roots = (rank, clock, closing_update, research_dataset, stock_pools, premarket_execution,
             premarket_execution_types)
    paths = [Path(__file__), *(Path(m.__file__) for m in roots)]
    return {p.name: sha256(p) for p in paths}


def _ref(folder, digest):
    if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("invalid_study_digest")
    return dict(path=f"reports/{KIND}/{folder}/{digest}.json", sha256=digest)


def _current_refs(settings):
    sources = clock.report_refs(settings)
    return {k: sources[k] for k in ("daily", "audit")}


def _has_history(doc, close, days):
    return all(doc.get("days", {}).get(d, {}).get("data") == close["days"][d]["data"] for d in days)


def _fixed(reg, settings, now):
    task = closing_update.plan(settings, now=now)
    previous, target, calendars = clock.sessions(settings, now)
    if (reg["kind"] != KIND or reg["policy"] != rank.policy() or reg["implementation"] != _implementation()
            or reg["dates"] != task["dates"] or reg["target"] != target or previous != reg["dates"][-1]
            or reg["refs"] != _current_refs(settings) or reg["calendar"] != task["calendars"]
            or reg["adjacent"] != calendars or clock.local(reg["registered_at"]) > now):
        raise ValueError("study_registration_or_inputs_changed")


def register(settings, *, write=False):
    now = datetime.now(BILLING_TIMEZONE)
    task = closing_update.plan(settings, now=now)
    previous, target, calendars = clock.sessions(settings, now)
    inputs = _current_refs(settings)
    reader = PublicationReader(settings)
    close = reader.json(inputs["daily"])
    report = reader.json(inputs["audit"])
    if (close["kind"] != closing_update.KIND or report["kind"] != after_close_audit.KIND
            or not len(task["dates"]) >= rank.WINDOW or task["dates"] != close["dates"]
            or task["dates"] != sorted(close["days"]) or close["as_of"] != previous
            or report["day"] != previous or report["daily_release"] != inputs["daily"]
            or not clock.local(close["published_at"]) <= clock.local(report["finished"]) <= now):
        raise ValueError("study_requires_current_dated_close")
    proposal = dict(kind=KIND, policy=rank.policy(), implementation=_implementation(),
                    refs=inputs, dates=task["dates"], target=target, calendar=task["calendars"],
                    adjacent=calendars, **FLAGS)
    registration = proposal | dict(registered_at=utc_now())
    brief = dict(protocol=fingerprint(proposal), through=previous, first=task["dates"][0],
                 target=target, families=list(rank.METHODS), **FLAGS)
    if not write:
        return brief
    root = settings.reports / KIND
    with exclusive_file_lock(root / "register.lock"):
        reader.confirm_unchanged()
        _fixed(registration, settings, datetime.now(BILLING_TIMEZONE))
        ref = write_object(settings, root / "registrations", registration)
        if reader.json(ref) != registration:
            raise ValueError("study_registration_readback")
        return brief | dict(registered_at=registration["registered_at"], registration=ref)


def _archives(reader, kind, folder):
    base = reader.settings.reports / kind / folder
    records = []
    for path in sorted(base.rglob("*.json")):
        if not re.fullmatch("[0-9a-f]{64}", path.stem):
            continue
        ref = dict(path=path.relative_to(reader.settings.warehouse).as_posix(), sha256=path.stem)
        doc = reader.json(ref)
        if doc["kind"] != kind:
            raise ValueError("study_wrong_archived_kind")
        records.append((ref, doc))
    return records


def _timing(close, days, deadline, releases, audits):
    """必须在当时存在同版本整窗及其检查，避免后来修订的行穿越时间。"""
    day = days[-1]
    end = datetime.fromisoformat(day + "T15:01:00+08:00")
    matching = [(ref, clock.local(doc["published_at"])) for ref, doc in releases
                if doc["as_of"] == day and _has_history(doc, close, days)
                and end <= clock.local(doc["published_at"]) < deadline]
    checked = []
    for ref, doc in audits:
        if doc["day"] != day or not any(doc["daily_release"] == p and t <= clock.local(doc["finished"]) < deadline
                                        for p, t in matching):
            continue
        if all((entry := doc["days"].get(k, {}).get("daily", {})).get("ok") is True
               and entry.get("ref") == close["days"][k]["data"] for k in days):
            checked.append(ref)
    return dict(releases=[r for r, _ in matching], daily_checks=checked)


def _inputs(reader, reg):
    close = reader.json(reg["refs"]["daily"])
    audit = reader.json(reg["refs"]["audit"])
    if close["dates"] != reg["dates"] or audit["daily_release"] != reg["refs"]["daily"]:
        raise ValueError("inconsistent_study_references")
    frames = {}
    for day in reg["dates"]:
        entry = close["days"][day]
        daily = audit["days"][day]["daily"]
        reader.file(entry["data"])
        meta = reader.json(entry["source"])
        if (daily["ref"] != entry["data"] or daily["ok"] is not True or meta["trade_date"] != day
                or entry["summary"]["securities"] != daily["expected"]):
            raise ValueError("unverified_study_source_" + day)
        prepared = rank.prepare(day, closing_update.load_day(reader.settings, day, close))
        if len(prepared) != daily["expected"]:
            raise ValueError("study_roster_mismatch")
        frames[day] = prepared
    return close, frames


def _count(data, day, target, timing):
    selected = data.eligible
    timely = selected & data.clock_complete_and_timely
    by_reason = {k: int(v) for k, v in data.reason.value_counts().items()}
    if sum(by_reason.values()) != len(data) or by_reason.get("historical_candidate", 0) != int(selected.sum()):
        raise ValueError("unexplained_study_exclusion")
    return dict(day=day, target=target, rows=len(data), historical_candidates=int(selected.sum()),
                prior_receipts_timely=int(timely.sum()), reasons=by_reason,
                clock=timing, orders=0, admitted=False)


def _compute(reader, reg):
    close, frames = _inputs(reader, reg)
    releases = _archives(reader, closing_update.KIND, "releases")
    audits = _archives(reader, after_close_audit.KIND, "runs")
    dates, frames_out, counts = reg["dates"], [], []
    for i in range(rank.WINDOW, len(dates) + 1):
        days = dates[i-rank.WINDOW:i]
        target = dates[i] if i < len(dates) else reg["target"]
        deadline = clock.cutoff(target)
        timing = _timing(close, days, deadline, releases, audits)
        data = rank.rank_window(days, frames, target, deadline)
        data["published_on_time"] = bool(timing["releases"])
        data["daily_check_on_time"] = bool(timing["daily_checks"])
        data["trade_admitted"] = False
        counts.append(_count(data, days[-1], target, timing))
        frames_out.append(data)
    data = pd.concat(frames_out, ignore_index=True)
    if data.duplicated(["trade_date", "stock_code"]).any():
        raise ValueError("study_duplicate_security_day")
    totals = dict(first=dates[0], through=dates[-1], sessions=len(dates), signals=len(counts),
                  rows=len(data), candidates=int(data.eligible.sum()),
                  receipt_timely=sum(x["prior_receipts_timely"] for x in counts),
                  timely_release=sum(bool(x["clock"]["releases"]) for x in counts),
                  timely_check=sum(bool(x["clock"]["daily_checks"]) for x in counts),
                  latest=counts[-1], methods=list(rank.METHODS), orders=0,
                  blockers=["development_only", "no_verified_current_session_state", "unverified_actual_fees",
                            "no_continuous_fill_test", "no_untouched_sample"], **FLAGS)
    evidence = dict(releases=[r for r, _ in releases], audits=[r for r, _ in audits])
    return data, counts, totals, evidence


def _read(settings, ref):
    reader = PublicationReader(settings)
    doc = reader.json(ref)
    source = doc["inputs"]
    registration = reader.json(source["registration"])
    summary = doc["summary"]
    if (ref != _ref("releases", ref["sha256"]) or doc["kind"] != KIND or registration["kind"] != KIND
            or fingerprint(source) != doc["version"] or summary["orders"] != 0
            or registration["target"] != summary["latest"]["target"]
            or any(summary[k] is not False or registration[k] is not False for k in FLAGS)
            or summary["signals"] != len(doc["days"]) or doc["days"][-1] != summary["latest"]
            or any(row["admitted"] is not False or row["orders"] for row in doc["days"])
            or sum(x["rows"] for x in doc["days"]) != summary["rows"]
            or sum(x["historical_candidates"] for x in doc["days"]) != summary["candidates"]
            or clock.local(registration["registered_at"]) > clock.local(doc["finished_at"])):
        raise ValueError("invalid_study_release")
    reader.file(source["candidates"])
    return dict(version=doc["version"], receipt=ref, registration=source["registration"],
                summary=summary, finished_at=doc["finished_at"])


def status(settings):
    path = settings.reports / KIND / "current.json"
    return _read(settings, json.loads(path.read_bytes())) if path.is_file() else None


def audit(settings, digest, *, write=False):
    reader = PublicationReader(settings)
    ref = _ref("registrations", digest)
    reg = reader.json(ref)
    _fixed(reg, settings, datetime.now(BILLING_TIMEZONE))
    data, counts, totals, evidence = _compute(reader, reg)
    reader.confirm_unchanged()
    if not write:
        return dict(registration=ref, summary=totals)
    root = settings.reports / KIND
    with exclusive_file_lock(root / "publish.lock"):
        previous = status(settings)
        if previous and previous["summary"]["through"] > totals["through"]:
            raise ValueError("study_day_regression")
        source = dict(registration=ref, evidence=evidence)
        candidates = _verified_copy(settings, data, root / "candidates" / (fingerprint(source) + ".parquet"))
        source["candidates"] = candidates
        version = fingerprint(source)
        if previous and previous["version"] == version:
            if previous["summary"] != totals:
                raise ValueError("study_changed_on_repeat")
            return previous
        record = dict(kind=KIND, version=version, inputs=source, days=counts, summary=totals,
                      finished_at=utc_now(), previous=previous["receipt"] if previous else None)
        receipt = write_object(settings, root / "releases", record)
        verified = _read(settings, receipt)
        if reader.json(receipt) != record:
            raise ValueError("study_release_readback")
        _fixed(reg, settings, datetime.now(BILLING_TIMEZONE))
        reader.confirm_unchanged()
        update_pointer(root / "current.json", receipt)
        return verified
