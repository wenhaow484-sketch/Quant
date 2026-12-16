"""Replay just the two disputed 2026-12-15 sessions and the first two immutable snapshot probes."""

from . import minute_intraday, minute_matched_replay as parent
from . import minute_snapshot_review as snapshot, minute_snapshot_review_run as probes
from . import minute_snapshot_review_store as store
from .infra.artifacts import file_reference, utc_now
from .infra.hashing import fingerprint

DAY = "2026-12-15"
CODES = ("688184.SH", "688581.SH")
RECEIPTS = (
    "d65e22d8ad7ff2d38ca18672ec0ed5aa9615a09d8c4b4dda79a8f71a54d18b49",
    "35aca393e0f7bd1120ed6395ce0e5fb910309944251321f0b6efc0d55bd7ef2b",
)
stamp = parent.stamp


def _window(settings, reader, inputs, data, completed, index, after):
    request = snapshot.task(index)
    digest = RECEIPTS[index]
    path = store.folder(settings, "runs/" + digest + ".json")
    ref = dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=digest)
    confirmed = file_reference(settings, store.request_folder(settings, request) / "confirmed.json")
    if request["day"] != DAY or request["code"] != CODES[index] or reader.json(confirmed) != ref:
        raise ValueError("wrong_day_review_snapshot_reference")
    report = probes._replay(settings, data, request, completed, ref)
    reader.file(ref)
    raw = reader.json(report["reply"])
    started = reader.json(report["attempt"])["started_at"]
    budget = report["budget"]
    if (
        report["stop"] is not False
        or budget["calls"] != 1
        or budget["unknown_billing_calls"]
        or budget["upper_bound_exceeded"]
        or not after <= stamp(started) <= stamp(raw["received"]) <= stamp(utc_now())
    ):
        raise ValueError("day_review_unconfirmed_or_mistimed_snapshot")
    points = snapshot.ticks(request, raw["result"])
    if len(points) != len(raw["result"]["tables"][0]["time"]):
        raise ValueError("day_review_duplicate_snapshot_time")
    inputs["snapshots"].append(
        dict(
            report=ref,
            confirmed=confirmed,
            attempt=report["attempt"],
            reply=report["reply"],
            plan_sha256=report["plan_sha256"],
            request=request,
        )
    )
    completed.append(probes._summary(report, ref))
    return (
        report["decision"],
        points,
        dict(
            snapshot_report_sha256=digest,
            snapshot_reply_sha256=report["reply"]["sha256"],
            snapshot_started_at=started,
            snapshot_received_at=raw["received"],
        ),
    )


def load(settings, db):
    frozen, ref, report, old, confirm = parent.load(settings)
    reader = frozen["reader"]
    task = minute_intraday.task(DAY, list(CODES))
    (link,) = [l for l in report["links"] if l["day"] == DAY]
    if (
        link["prior"] is not False
        or link["batch"] != fingerprint(task)
        or link["counts"].get("disputed") != 2
        or ref["sha256"] != store.PARENT
        or frozen["manifest"]["sha256"] != store.MANIFEST
        or frozen["version"] != store.VERSION
    ):
        raise ValueError("day_review_wrong_scope")
    keys = {(DAY, code) for code in CODES}
    cases = store._cases(settings, db, frozen, link, task, keys)
    if set(cases) != keys:
        raise ValueError("day_review_incomplete_cases")
    data = dict(parent=ref, cases=cases)
    part = frozen["days"][DAY]["source"]
    manifest = reader.json(part)
    items = {code: frozen["active"][DAY, code][0] for code in CODES}
    if manifest["trade_date"] != DAY or parent._existing(db, old, manifest, items):
        raise ValueError("day_review_partition_changed")
    raw = {
        i["stock_code"]: i["adjustments"]["plain"]
        for i in frozen["source"]["items"]
        if i["trade_date"] == DAY
    }
    comparisons = {r["stock_code"]: r for r in reader.json(link["evidence"])["rows"]}
    if set(raw) != set(CODES) or set(comparisons) != set(CODES):
        raise ValueError("day_review_wrong_original_keys")
    inputs = dict(
        resolution=frozen["manifest"],
        resolution_version=frozen["version"],
        intraday=ref,
        intraday_rules=report["rules"],
        comparison=link["evidence"],
        source_partition=part,
        partition_published_at=manifest["published_at"],
        snapshots=[],
        snapshot_rules=store.rules(),
    )
    completed, records = [], []
    finished = after = stamp(report["finished_at"])
    for index, code in enumerate(CODES):
        case, item, proof, side = cases[DAY, code], items[code], comparisons[code], raw[code]
        if (
            item["security_id"] != code
            or item["level"] != "daily_exact"
            or item["previous_review"] is not False
            or not item["daily_evidence"]
            or side["status"] != "daily_price_difference"
            or not stamp(side["source"]["observed_at"]) <= stamp(manifest["published_at"]) <= finished
            or proof["research_ready"] is not False
            or proof["matched_same_labels"] is not False
        ):
            raise ValueError("day_review_original_evidence_changed")
        bindings = parent._observations(reader, item, proof, link, side["source"], finished)
        decision, points, observations = _window(settings, reader, inputs, data, completed, index, after)
        after = stamp(observations["snapshot_received_at"])
        records.append((code, case, item, decision, points, bindings | observations))

    def recheck():
        confirm()
        old.confirm_unchanged()

    return inputs, records, recheck
