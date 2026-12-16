"""Replay Q042 without changing its rules, rejection, raw responses or original minute evidence."""

from datetime import datetime
from pathlib import Path

from . import minute_boundary as boundary, minute_boundary_run as legacy, minute_boundary_store as store
from .config import within_root
from .infra.hashing import fingerprint, sha256
from .infra.publication import PublicationReader

PARENT = "a32dbb2e88305babdf43cdadefeaaa6920f5b87f7360cb75441dbddad9533140"
KIND = "minute_boundary_followup_v1"
REJECTED = ("2024-07-26", "688395.SH")
REMAINING = (("2024-05-08", "688501.SH", 109194), ("2025-12-09", "688656.SH", 116034))
FIELDS = boundary.snapshot.FIELDS


def folder(settings, suffix):
    return within_root(settings.reports, store.intraday.KIND + "/" + KIND + "/" + suffix)


def rules():
    files = (__file__, Path(__file__).with_name("minute_boundary_followup_run.py"))
    return store.rules() | {Path(path).name: sha256(path) for path in files}


def _split(task, result):
    """Preserve original points and billing. Only a contiguous pre-trade prefix can be price-less."""
    tables, spent = result.get("tables"), result.get("dataVol")
    if (type(result.get("errorcode")) is not int or result["errorcode"] != 0
            or not isinstance(tables, list) or len(tables) != 1
            or type(spent) is not int or not 0 < spent <= task["upper"]):
        raise ValueError("invalid_boundary_response")
    table = tables[0]
    data, times = table["table"], table["time"]
    if (table["thscode"] != task["code"] or not isinstance(times, list) or not isinstance(data, dict)
            or set(data) != set(FIELDS) or any(not isinstance(x, list) or len(x) != len(times) for x in data.values())
            or spent != len(FIELDS) * len(times)):
        raise ValueError("invalid_boundary_shape")
    prefix = []
    first_trade = None
    for i, time in enumerate(times):
        missing = [data[k][i] is None for k in FIELDS[:4]]
        volume, amount = data["volume"][i], data["amount"][i]
        if any(missing):
            if (not all(missing) or i != len(prefix) or type(volume) not in (float, int)
                    or type(amount) not in (float, int) or volume != 0 or amount != 0):
                raise ValueError("invalid_blank_price")
            if (not task["query"]["starttime"] <= time <= task["query"]["endtime"]
                    or datetime.fromisoformat(time).strftime("%Y-%m-%d %H:%M:%S") != time
                    or (i and time <= times[i - 1])):
                raise ValueError("invalid_pretrade_clock")
            prefix.append(dict(time=time, **{k: data[k][i] for k in FIELDS}))
        elif first_trade is None and volume and amount:
            first_trade = dict(time=time, **{k: data[k][i] for k in FIELDS})
    n = len(prefix)
    if first_trade is None or (n and times[n] <= times[n - 1]):
        raise ValueError("missing_or_conflicting_first_trade")
    if not n:
        return result, prefix, first_trade
    # The frozen parser checks its input shape against dataVol. For this local view only, count
    # the cells in the quoted slice. Persist the complete source charge separately, never this view.
    quoted = dict(table={k: values[n:] for k, values in data.items()}, thscode=task["code"], time=times[n:])
    view = result | dict(tables=[quoted], dataVol=len(quoted["time"]) * len(FIELDS))
    return view, prefix, first_trade


def assess(task, case, result):
    quoted, prefix, first = _split(task, result)
    decision = boundary.assess(task, case, quoted)
    return decision | dict(
        blank_prefix=prefix, first_trade_snapshot=first, original_ticks=len(result["tables"][0]["time"]),
        original_charged_cells=result["dataVol"], imputed_prices=False, rejected_points_replaced=False,
    )


def _old_record(settings, reader, data):
    path = store.folder(settings, f"runs/{PARENT}.json")
    ref = dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=PARENT)
    chain = [*reader.json(ref)["prior"], ref]
    if len(chain) != 19 or len(data["tasks"]) != 21:
        raise ValueError("unexpected_legacy_scope")
    records = [legacy._replay(settings, reader, data, chain[:i], item) for i, item in enumerate(chain)]
    rejected = records[-1]
    old = legacy._stats(records[:-1])
    task = rejected["request"]
    if (any(row["stop"] for row in records[:-1]) or old["episodes"] != 36 or old["supports_ifind"] != 36
            or (task["day"], task["code"]) != REJECTED or rejected["stop"] != "invalid_snapshot"
            or rejected["decision"] != dict(status="invalid_snapshot", reason="invalid_snapshot_activity")):
        raise ValueError("legacy_rejection_not_reproduced")
    return chain, rejected, old


def source(settings):
    data = store.source(settings)
    reader = PublicationReader(settings)
    chain, old, prior = _old_record(settings, reader, data)
    task = old["request"]
    result = reader.json(old["reply"])["result"]
    decision = assess(task, legacy._case(data, task), result)
    reader.confirm_unchanged()
    first = decision["first_trade_snapshot"]
    if (decision["original_ticks"] != 1135 or len(decision["blank_prefix"]) != 15
            or fingerprint([first["time"], float(first["volume"]), float(first["amount"])])
            != "923e8085c3cda3df49f34925291c638ba778ee1a72a0f430172883e72419f344"):
        raise ValueError("unexpected_opening_prefix")
    pending = data["tasks"][19:]
    if tuple((t["day"], t["code"], t["upper"]) for t in pending) != REMAINING:
        raise ValueError("unapproved_followup_window")
    replay = dict(kind=KIND, rules=rules(), source=data["source"], chain=chain, prior_summary=prior,
                  rejected_request=task, old_rejection=old["decision"], old_reply=old["reply"],
                  reanalysis=decision, enabled=decision["first_boundary"] == {"supports_ifind": 6}
                  and decision["rejoined"] == 6, research_ready=False, replaces_minutes=False)
    return dict(replay=replay, pending=pending, cases={k: data["cases"][k] for k in (x[:2] for x in REMAINING)})


def digest(data, receipts):
    return fingerprint(dict(replay=data["replay"], approved=data["pending"], previous=receipts))
