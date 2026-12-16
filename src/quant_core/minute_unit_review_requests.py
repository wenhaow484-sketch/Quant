"""Fixed requests only. Meter authentication/quota traffic and reserve across producers before each send."""

from datetime import datetime
import json
from time import monotonic

from . import minute_crosscheck as daily, minute_intraday as minute, minute_crosscheck_run as controls
from . import minute_unit_review_checks as checks, minute_unit_review_sources as source, ths_history
from .config import within_root
from .ifind_auction_job import CHINA, ServiceError
from .infra.artifacts import file_reference, json_new, utc_now
from .infra.hashing import fingerprint
from .infra.publication import write_object
from .ths_history_budget import HistoryProvider, Limits, Paused, update_due
from .ths_index_job import budgeted_request
from .ths_index_provider import ThsIndexProvider

SECONDS = 420


def folder(settings, task):
    return source.root(settings, "requests/" + fingerprint(task))


def _duplicate(task, ep, query):
    if task["endpoint"] != ep:
        return False
    params = query.get("reqBody", query)
    if not set(task["codes"]).intersection(params["codes"].split(",")):
        return False
    if ep == daily.BASIC:
        return any(i["indicator"] == daily.traded.COUNT for i in params["indipara"])
    if ep == daily.MARKET:
        return True
    scope = params.get("functionpara", {})
    return (
        scope.get("CPS") == "no"
        and str(scope.get("Interval")) == "1"
        and params["starttime"] <= task["query"]["starttime"]
        and params["endtime"] >= task["query"]["endtime"]
    )


def duplicate(settings, task):
    day = task["day"]
    for name in ("intraday_v1", "crosscheck_v1"):
        parent = within_root(settings.reports, f"{source.minute_source.KIND}/{name}/requests/{day}")
        for path in parent.glob("*/attempt.json"):
            other = json.loads(path.read_bytes())["request"]
            if _duplicate(task, other["endpoint"], other["query"]):
                return True
    for path in (settings.raw / "ifind").glob(f"*/{day}/{task['endpoint']}/receipts/*.json"):
        obj = json.loads(path.read_bytes())
        if _duplicate(task, obj["endpoint"], obj["query"]):
            return True
    return False


def confirmed(settings, reader, task):
    path = folder(settings, task)
    if not path.exists():
        return None
    marker = path / "confirmed.json"
    if not marker.is_file():
        raise Paused("uncertain_previous_attempt")
    confirmation = file_reference(settings, marker)
    link = reader.json(confirmation)
    if (
        reader.file(link["attempt"]) != path / "attempt.json"
        or reader.file(link["receipt"]) != path / "receipts" / (link["receipt"]["sha256"] + ".json")
        or len(list((path / "receipts").glob("*.json"))) != 1
    ):
        raise ValueError("unit_review_ambiguous_receipt")
    intent = reader.json(link["attempt"])
    authorized = reader.json(intent["plan"])
    if (
        fingerprint(authorized) != intent["plan_sha256"]
        or authorized["blocked_by"]
        or task not in authorized["selected"]
        or reader.file(intent["plan"]) != source.root(settings, "plans/" + intent["plan"]["sha256"] + ".json")
    ):
        raise ValueError("unit_review_unbound_authorization")
    raw = reader.json(link["receipt"])
    parsed = checks.validate(reader, task, link["receipt"])
    if (
        intent["task"] != task
        or raw["attempt"] != link["attempt"]
        or link["charged"] != parsed["charged"]
        or not datetime.fromisoformat(intent["started_at"])
        <= datetime.fromisoformat(parsed["observed_at"])
        <= datetime.fromisoformat(utc_now())
    ):
        raise ValueError("unit_review_invalid_request_binding")
    return link | dict(confirmed=confirmation), parsed


def inventory(settings, data, *, pinned=None):
    reader = data["reader"]
    tasks = [t for group in data["batches"] for t in group]
    if pinned is not None and len(pinned) > len(tasks):
        raise ValueError("unit_review_excess_receipts")
    links, known, pending = [], {}, []
    blocked = None
    for i, task in enumerate(tasks):
        if pinned is not None and i >= len(pinned):
            pending.append(task)
            continue
        try:
            record = confirmed(settings, reader, task)
        except Paused as exc:
            if pinned is not None:
                raise ValueError("unit_review_changed_receipt") from exc
            blocked = blocked or str(exc)
            pending.append(task)
            continue
        if not record:
            if pinned is not None:
                raise ValueError("unit_review_missing_receipt")
            pending.append(task)
            if duplicate(settings, task):
                blocked = blocked or "external_request_overlap"
            continue
        link, parsed = record
        if pending or (pinned is not None and pinned[i] != link):
            raise ValueError("unit_review_out_of_order_receipts")
        known[fingerprint(task)] = parsed
        links.append(link)
    return links, known, pending, blocked


def pilot(data, known):
    first = data["batches"][0]
    if len(known) < len(first):
        return "pending"
    rows = checks.batch(data, first, known)
    if all(r["complete_evidence"] and r["observations"]["comparable"] for r in rows):
        return "passed"
    return "unresolved"


def select(data, known, pending):
    # The first submitted group is isolated. All permitted follow-ups still need a newly pinned plan.
    groups = []
    for group in data["batches"]:
        left = [t for t in group if t in pending]
        if not left:
            continue
        if controls._cost(groups + [left])["market"] > Limits().max_market_cells:
            break
        groups.append(left)
        if group == data["batches"][0]:
            break
    return groups


def prepare(settings, data):
    links, known, pending, blocked = inventory(settings, data)
    passed = pilot(data, known)
    if passed == "unresolved":
        blocked = blocked or "pilot_not_comparable"
    now = datetime.now(CHINA)
    gate = ths_history.admission(settings, now)
    reserves = ths_history._reserves(settings, gate) if gate["ready"] else None
    if pending and (not gate["ready"] or gate["day"] < max(source.DAYS)):
        blocked = blocked or "closing_pending"
    if pending and update_due(now, SECONDS):
        blocked = blocked or "scheduled_update_due"
    groups = [] if blocked else select(data, known, pending)
    selected = [t for g in groups for t in g]
    plan = dict(
        input_hash=fingerprint(data["inputs"]),
        links=links,
        selected=selected,
        upper=controls._cost(groups),
        reserves=reserves,
        close_day=gate["day"],
        pilot=passed,
        blocked_by=blocked,
        remaining=controls._cost(
            [[t for t in g if t in pending] for g in data["batches"] if any(t in pending for t in g)]
        ),
    )
    return plan, known


class OneShot(controls._OneShot):
    allowed = None

    def request(self, endpoint, body):
        if endpoint == "get_data_volume":
            return super().request(endpoint, body)
        expected, self.allowed = self.allowed, None
        if (
            not self.token
            or expected is None
            or expected["endpoint"] != endpoint
            or expected["query"] != body
            or endpoint not in (*daily.ENDPOINTS, minute.ENDPOINT)
        ):
            raise ServiceError("unexpected_unit_review_request")
        return self.post(endpoint, {"access_token": self.token}, body)


def send(settings, reader, provider, reserves, task, plan_hash, authorization):
    path = folder(settings, task)
    if path.exists() or duplicate(settings, task):
        raise Paused("unit_review_duplicate_request")
    refs = {}

    def fetch():
        provider.check_time()
        json_new(
            path / "attempt.json",
            dict(task=task, plan=authorization, plan_sha256=plan_hash, started_at=utc_now()),
        )
        attempt = file_reference(settings, path / "attempt.json")
        provider.client.allowed = task
        try:
            reply = dict(result=provider.client.request(task["endpoint"], task["query"]))
        except ServiceError as exc:
            reply = dict(failure=exc.category)
        ref = write_object(
            settings,
            within_root(path, "receipts"),
            dict(
                attempt=attempt,
                endpoint=task["endpoint"],
                query=task["query"],
                observed_at=utc_now(),
                **reply,
            ),
        )
        refs.update(receipt=ref, attempt=attempt)
        return reply.get("result", {})

    queued = reserves["market"] if task["kind"] == "market" else reserves["basic"] + reserves["auction"]
    budgeted_request(settings, provider, task["kind"], task["upper"], fetch, queued_reserve=queued)
    if provider.overrun or provider.unknown:
        raise Paused("unit_review_unknown_charge")
    parsed = checks.validate(reader, task, refs["receipt"])
    json_new(path / "confirmed.json", refs | dict(charged=parsed["charged"]))
    link, checked = confirmed(settings, reader, task)
    if parsed != checked:
        raise ValueError("unit_review_receipt_readback_changed")
    return link, checked


def collect(settings, data, plan):
    upper = plan["upper"]
    limits = Limits(
        max_calls=upper["business_calls"],
        max_cells=upper["cells"],
        max_market_cells=max(1, upper["market"]),
        max_basic_cells=max(1, upper["basic"]),
        max_seconds=SECONDS,
    ).validate()
    origin = datetime.now(CHINA)
    client = OneShot()
    provider = HistoryProvider(ThsIndexProvider(client), limits, origin, plan["close_day"], independent=True)
    provider.deadline = monotonic() + SECONDS
    client.http = controls._MeteredSession(client.http, provider, upper["http_upper"])
    reason = None
    try:
        authorization = write_object(settings, source.root(settings, "plans"), plan)
        if data["reader"].json(authorization) != plan:
            raise ValueError("unit_review_plan_readback")
        for task in plan["selected"]:
            provider.check_time()
            send(settings, data["reader"], provider, plan["reserves"], task, fingerprint(plan), authorization)
    except Paused as exc:
        reason = str(exc)
    except ServiceError as exc:
        reason = exc.category
    except (ValueError, TypeError, KeyError, IndexError, ArithmeticError) as exc:
        reason = "quota_reserve" if str(exc).startswith("quota_reserve") else "invalid_receipt_or_billing"
    finally:
        actual = provider.summary() | dict(http_calls=client.http.calls)
        client.http.close()
    return reason, actual
