"""Review the continuous, newly indexed history before the fixed ordinary-minute baseline."""

from contextlib import nullcontext
from datetime import date
import json
from pathlib import Path
import re

from . import collection_checks, minute_amount_bounds as bounds, minute_catalog, minute_conflicts
from . import minute_history_checks, minute_job, minute_opening, minute_quality, minute_readback
from . import minute_release_policy, minute_source
from .config import within_root
from .infra.artifacts import file_reference, utc_now
from .infra.database import memory_database
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader, update_pointer, write_object

CONTRACT = "minute-history-review-v1"
FOLDER = minute_source.KIND + "/history_checks_v1"
SIZE = 512
PLAN = ("41fceebd673531507b67921e223d9977777bcae0257f98478202092ad3d4d6da", 3375, "2013-01-04", "2026-11-27")


def _require(valid, reason):
    if not valid:
        raise ValueError("minute_history_" + reason)


def _digest(value):
    _require(isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value), "digest")
    return value


def _implementation():
    modules = (minute_history_checks, minute_conflicts, minute_opening, minute_source, minute_readback,
               minute_quality, minute_release_policy, bounds, collection_checks)
    paths = [__file__, *(m.__file__ for m in modules)]
    _require(all(paths), "invalid_rule_path")
    return {Path(p).name: sha256(p) for p in paths if p}


def _context(settings):
    folder = minute_job.job_folder(settings, minute_job.START, minute_job.END, SIZE)
    ref, plan = minute_job._read_plan(settings, folder, minute_job.START, minute_job.END, SIZE)
    days = plan["days"]
    _require(days and (ref["sha256"], len(days), min(days), max(days)) == PLAN, "wrong_history_plan")
    anchor = dict(path=f"reports/{minute_source.KIND}/conflicts_v1/ranges/{bounds.RANGE}.json",
                  sha256=bounds.RANGE)
    baseline = PublicationReader(settings).json(anchor)
    days = [p["day"] for p in baseline["days"]]
    _require(baseline["contract"] == minute_conflicts.CONTRACT and baseline["next_day"] is None and days
             and days == sorted(set(days)) and days[0] == baseline["start"] and days[-1] == baseline["through"]
             and len(days) == baseline["reviewed_days"] == baseline["registered_days"]
             and days[0] in plan["days"], "base")
    context = dict(contract=CONTRACT, plan=ref, anchor=anchor, first_baseline=days[0], rules=_implementation())
    return context, plan, folder


def _scope(settings, start):
    context, plan, folder = _context(settings)
    edge = context["first_baseline"]
    historical = sorted(d for d in plan["days"] if d < edge)
    indexed = list(reversed(minute_catalog.partitions(settings, minute_job.START, edge)))
    older = [p for p in indexed if p["day"] < edge]
    _require(older, "no_new_history")
    if start is None:
        start = older[0]["day"]
    _require(isinstance(start, str) and date.fromisoformat(start).isoformat() == start
             and start in historical, "invalid_start")
    parts = [p for p in older if p["day"] >= start]
    dates = [p["day"] for p in parts]
    _require(dates == [d for d in historical if d >= start], "missing_or_unexpected_day")
    with minute_catalog.connect(settings, read_only=True) as db:
        rows = db.execute("""select trade_date::varchar,plain,post,coverage from minute_partitions
                            where trade_date>=? and trade_date<? order by trade_date""", [start, edge]).fetchall()
    _require([r[0] for r in rows] == dates, "catalog_race")
    members = []
    for part, (day, *paths) in zip(parts, rows, strict=True):
        saved = file_reference(settings, folder / "days" / (day + ".json"))
        members.append(dict(day=day, source=part["ref"], catalog=fingerprint(part), checkpoint=saved,
                            files=dict(zip(minute_catalog.TABLES, paths, strict=True))))
    selection = dict(context=context, members=members)
    return selection, plan, parts, len(older) - len(parts)


def _info(selection):
    members = selection["members"]
    return dict(start=members[0]["day"], through=members[-1]["day"], days=len(members),
                plan_sha256=fingerprint(selection), **bounds.FLAGS)


def plan(settings, start=None):
    selected, _, _, more = _scope(settings, start)
    return dict(status="plan", **_info(selected), registered_earlier=more)


def _ref(digest):
    return dict(path=f"reports/{FOLDER}/releases/{_digest(digest)}.json", sha256=digest)


def _load(settings, ref):
    _require(ref == _ref(ref["sha256"]), "invalid_ref")
    obj = PublicationReader(settings).json(ref)
    _require(obj["kind"] == CONTRACT and obj["info"] == _info(obj["selection"])
             and all(obj["info"][k] is v for k, v in bounds.FLAGS.items())
             and obj["version"] == fingerprint(obj["inputs"])
             and obj["inputs"]["scope"] == obj["info"]["plan_sha256"]
             and [d["day"] for d in obj["inputs"]["days"]] ==
             [p["day"] for p in obj["selection"]["members"]], "release")
    collection_checks._validate_stats(obj["inputs"]["summary"]["plain"])
    return obj


def _current(settings):
    pointer = within_root(settings.reports, FOLDER) / "current.json"
    if not pointer.exists():
        return None, None
    ref = json.loads(pointer.read_bytes())
    return ref, _load(settings, ref)


def _result(obj, ref, phase, more):
    return dict(status=phase, **obj["info"], summary=obj["inputs"]["summary"], receipt=ref,
                version=obj["version"], published_at=obj["published_at"], registered_earlier=more)


def status(settings):
    """Use the last immutable result. Only compare metadata, without fetching or scanning bars."""
    ref, obj = _current(settings)
    if obj is None:
        return None
    selected, _, _, more = _scope(settings, obj["info"]["start"])
    _require(selected == obj["selection"], "source_changed")
    return _result(obj, ref, "released", more)


def _measure(settings, root, selection, frozen, parts, write):
    checked, conflicts = [], []
    witnesses = PublicationReader(settings)
    for member, part in zip(selection["members"], parts, strict=True):
        with memory_database(threads=2, memory_limit="1536MB") as db:
            key = frozen["days"][member["day"]]
            source = frozen["sources"][key]
            _require(fingerprint(source) == key, "daily_source")
            one, items = minute_history_checks.measure(
                settings, db, root, selection["context"], part, member["checkpoint"],
                source, member["files"], witnesses, write=write)
            checked.append(one)
            conflicts.extend(items)
    amounts = [p["amounts"] for p in checked]
    plain = bounds._aggregate(amounts)
    collection_checks._validate_stats(plain)
    distances = {k: sum(p["distances"][k] for p in amounts) for k in amounts[0]["distances"]}
    summary = dict(prices=minute_conflicts._summary(parts, conflicts), plain=plain, distances=distances)
    inputs = dict(scope=fingerprint(selection), days=checked, summary=summary)
    witnesses.confirm_unchanged()
    return inputs


def review(settings, *, start=None, write=False, plan_sha256=None, receipt_sha256=None):
    """Publish only with a frozen scope. Full verification never updates the current pointer."""
    _require(type(write) is bool and (write == (plan_sha256 is not None)) and (write == (start is not None))
             and (write != (receipt_sha256 is not None)), "review_mode")
    root = within_root(settings.reports, FOLDER)
    with exclusive_file_lock(root / "writer.lock") if write else nullcontext():
        if write:
            prior, old = _current(settings)
        else:
            prior = _ref(receipt_sha256)
            old = _load(settings, prior)
            start = old["info"]["start"]
            plan_sha256 = old["info"]["plan_sha256"]
        selected, frozen, parts, more = _scope(settings, start)
        info = _info(selected)
        _require(_digest(plan_sha256) == info["plan_sha256"], "plan_changed")
        if old:
            n = old["info"]["days"]
            same_rules = old["selection"]["context"]["rules"] == selected["context"]["rules"]
            comparable = old["selection"]["context"] | dict(rules=selected["context"]["rules"])
            _require(comparable == selected["context"] and old["selection"]["members"] == selected["members"][-n:],
                     "prior_changed_or_lost")
        inputs = _measure(settings, root, selected, frozen, parts, write)
        latest, _, _, more = _scope(settings, start)
        _require(latest == selected, "changed_during_review")
        if old and same_rules:
            _require(inputs["days"][-n:] == old["inputs"]["days"], "prior_day_mismatch")
        if not write or (old and old["selection"] == selected):
            _require(old["inputs"] == inputs, "replay_mismatch")
            return _result(old, prior, "reused" if write else "verified", more)
        obj = dict(kind=CONTRACT, selection=selected, info=info, inputs=inputs, version=fingerprint(inputs),
                   previous=prior, published_at=utc_now())
        ref = write_object(settings, root / "releases", obj)
        _require(_load(settings, ref) == obj, "release_readback")
        _require(_current(settings)[0] == prior, "changed_pointer")
        update_pointer(root / "current.json", ref)
        _require(_current(settings)[0] == ref, "pointer_readback")
        return _result(obj, ref, "published", more)
