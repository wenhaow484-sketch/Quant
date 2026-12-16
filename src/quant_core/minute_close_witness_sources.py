"""Replay the pinned Q-029 pilot and independently reread the primary observation fields."""

from collections import Counter
from datetime import datetime

from . import minute_crosscheck as daily
from . import minute_intraday as intraday
from . import minute_intraday_run as pilot
from . import minute_opening
from .infra.database import memory_database
from .infra.hashing import fingerprint
from .infra.publication import PublicationReader
from .minute_source import METHODS

VERSION = "35c17141940228a370bec7e2ba0a1e6e1db9c5bdd02da917d464bce4ce8fed91"
MANIFEST = "d0624346ab69a856ec169f752b3f5300bd08b82a9ff4137072a73e2f8e8ceb81"
RECEIPT = "f2b2f5dbafe1aefb281b1ba2713ca7e845bb8d82e714a9ac49226e337264c6a6"
SCOPE = {"2024-10-09": 1, "2026-09-11": 75}


def require(ok, reason):
    if not ok:
        raise ValueError("close_witness_" + reason)


def _stamp(value, day, finished):
    stamp = datetime.fromisoformat(value)
    earliest = datetime.fromisoformat(day + "T15:00:00+08:00")
    require(stamp.utcoffset() is not None and earliest <= stamp <= finished, "receipt_time")
    return value


def _day_quotes(db, reader, ref, day, codes):
    result = db.execute(
        """select stock_code,security_id,open,high,low,close,volume_shares,amount_cny
           from read_parquet(?,hive_partitioning=false)
           where trade_date=? and stock_code=any(?) order by stock_code""",
        [str(reader.file(ref)), day, codes],
    ).fetchall()
    require([r[0] for r in result] == codes, "frozen_scope")
    return {
        code: (identity, dict(zip(daily.FIELDS, prices, strict=True))) for code, identity, *prices in result
    }


def _primary(reader, ref, endpoint, day, finished):
    receipt = reader.json(ref)
    require(receipt["method"] == endpoint, "native_endpoint")
    return dict(
        endpoint=endpoint,
        receipt=ref,
        data=receipt["data"],
        observed_at=_stamp(receipt["observed_at"], day, finished),
    )


def _external(record, labels):
    data = record["table"]
    require(
        record["time"] == labels
        and set(data) == set(intraday.FIELDS)
        and all(len(col) == len(labels) for col in data.values()),
        "external_clock",
    )
    return [{k: data[k][i] for k in intraday.FIELDS} for i in range(len(labels))]


def _extract(db, reader, link, items, finished, measure):
    proof = reader.json(link["evidence"])
    day = link["day"]
    codes = sorted(code for d, code in items if d == day)
    task = intraday.task(day, codes)
    inputs = proof["inputs"]
    require(
        inputs["request"] == task
        and inputs["high_frequency"] == link["receipt"]
        and fingerprint(task) == link["batch"]
        and inputs["resolution"]["sha256"] == MANIFEST
        and proof["research_ready"] is False
        and [r["stock_code"] for r in proof["rows"]] == codes,
        "comparison_binding",
    )
    response = reader.json(link["receipt"])
    external = intraday.tables(response, task)
    require(sorted(external) == codes, "external_scope")
    first = items[day, codes[0]]
    conflict = reader.json(first["conflict_day"])
    source = reader.json(conflict["inputs"]["source"])
    require(source["trade_date"] == day, "conflict_day")
    plain = minute_opening.raw_stocks(db, reader, source, "plain", codes)
    post = minute_opening.raw_stocks(db, reader, source, "post", codes)
    frozen = conflict["evidence"]["frozen_daily"]
    quotes = _day_quotes(db, reader, frozen, day, codes)
    responses = {
        ep: daily._receipt(reader, ref, daily.request(day, codes, ep))
        for ep, ref in first["independent_receipts"].items()
    }
    require(set(responses) == set(daily.ENDPOINTS), "daily_sources")
    refs = dict(
        comparison=link["evidence"],
        conflict=first["conflict_day"],
        panda_manifest=conflict["inputs"]["source"],
        frozen_daily=frozen,
        source_published_at=_stamp(source["published_at"], day, finished),
        ifind_minute=dict(
            endpoint=intraday.ENDPOINT,
            receipt=link["receipt"],
            observed_at=_stamp(response["observed_at"], day, finished),
            request_options=task["query"]["functionpara"],
            reported_fields=list(intraday.FIELDS),
            reported_datatype=response["result"].get("datatype"),
        ),
        ifind_daily={
            ep: dict(endpoint=ep, receipt=r["receipt"], observed_at=_stamp(r["observed_at"], day, finished))
            for ep, r in responses.items()
        },
    )
    grid = minute_opening.session(day)
    labels = grid.strftime("%Y-%m-%d %H:%M").tolist()
    measured = []
    for row in proof["rows"]:
        code = row["stock_code"]
        item = items[day, code]
        identity, quote = quotes[code]
        prices = responses[daily.MARKET]["values"][code]
        count = responses[daily.BASIC]["values"][code][daily.traded.COUNT]
        require(
            row["day"] == day
            and row["security_id"] == item["security_id"] == identity
            and row["conflict_day"] == item["conflict_day"] == first["conflict_day"]
            and item["independent_receipts"] == first["independent_receipts"]
            and row["source_level"] == item["level"]
            and row["status"] == "close_quarantined"
            and row["exact_clock"] is True
            and row["research_ready"] is False
            and row["original_status_unchanged"] is True,
            "identity_or_status",
        )
        require(
            prices == item["ifind_quote"]
            and count == item["ifind_daily_trades"]
            and quote
            == item["frozen_ohlc"] | dict(volume=item["daily_shares"], amt=item["daily_amount_cny"]),
            "changed_daily_quote",
        )
        (pr, p), (ar, a) = plain[code], post[code]
        require(
            pr == row["panda_receipt"]
            and ar == row["post_receipt"]
            and all(minute_opening.valid_clock(f, grid, code) for f in (p, a)),
            "native_clock",
        )
        ordinary = p[[*intraday.FIELDS, "num_trades"]].to_dict("records")
        independent = _external(external[code], labels)
        # Never read adjusted prices or adjusted volume as unadjusted evidence.
        adjusted = a[["num_trades", "amount"]].to_dict("records")
        end = row["close_window"][-1]
        require(
            end["time"] == labels[-1] and end["ifind"] == independent[-1] and end["panda"] == ordinary[-1],
            "changed_terminal",
        )
        changes = intraday._post_activity(item, ordinary, a, labels)
        require(list(changes.values()) == row["close_review"]["post_activity_differences"], "post_changes")
        measured.append(
            measure(
                dict(
                    day=day,
                    stock_code=code,
                    security_id=identity,
                    comparison=row,
                    plain=ordinary,
                    external=independent,
                    post=adjusted,
                    frozen=quote,
                    history=prices,
                    daily_count=count,
                    post_changes=changes,
                    labels=labels,
                    plain_source=_primary(reader, pr, METHODS["plain"], day, finished),
                    post_source=_primary(reader, ar, METHODS["post"], day, finished),
                )
            )
        )
    return refs, measured


def replay(settings, measure):
    verification = pilot.verify(settings, VERSION, MANIFEST, RECEIPT)
    require(
        verification["status"] == "verified"
        and verification["receipt"]["sha256"] == RECEIPT
        and verification["research_ready"] is False
        and verification["replaces_minutes"] is False,
        "unverified_pilot",
    )
    reader = PublicationReader(settings)
    report = reader.json(verification["receipt"])
    require(report["source"]["sha256"] == MANIFEST and report["source_version"] == VERSION, "resolution_pin")
    resolution = reader.json(report["source"])
    all_items = reader.json(resolution["evidence"])["rows"]
    selected = [i for i in all_items if i["level"] == "plain_activity_shortfall"]
    items = {(i["day"], i["stock_code"]): i for i in selected}
    links = [link for link in report["links"] if link["prior"] is False]
    require(
        len(items) == len(selected)
        and Counter(i["day"] for i in selected) == SCOPE
        and sorted(x["day"] for x in links) == sorted(SCOPE),
        "scope",
    )
    finished = datetime.fromisoformat(report["finished_at"])
    require(finished.utcoffset() is not None, "run_time")
    rows, sources = [], {}
    with memory_database() as db:
        for link in links:
            refs, batch = _extract(db, reader, link, items, finished, measure)
            sources[link["day"]] = refs
            rows.extend(batch)
    require(sorted((r["day"], r["stock_code"]) for r in rows) == sorted(items), "output_scope")
    reader.confirm_unchanged()
    return dict(
        verification=verification,
        finished_at=report["finished_at"],
        source=report["source"],
        resolution_rows=resolution["evidence"],
        sources=sources,
        rows=rows,
    )
