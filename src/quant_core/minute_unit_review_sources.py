"""Freeze the exact missing ordinary unit pairs in the historical amount-bounds scope."""

from datetime import datetime

from . import minute_amount_bounds as bounds, minute_intraday_store as store, minute_opening
from . import minute_intraday as minute, minute_crosscheck as daily, minute_source, opening_auction
from .config import within_root
from .infra.database import memory_database
from .infra.hashing import fingerprint
from .infra.publication import PublicationReader

RANGE = "120eba47de6980dafebe490ca86e640caab23689764e98f6dfa1d20d70644c6c"
WITNESS = "7cc5a6a731403dd499363b012a5750affa0e5a82b39d5ec29f7504b197001988"
DAYS = {"2024-10-09": 3, "2026-09-11": 38, "2026-11-10": 81, "2026-11-23": 4, "2026-11-24": 384}
AUCTIONS = dict(
    zip(
        DAYS,
        (
            "a5d17ae8194b1be1638fb73f75712c85ddf2d3308ee60e71ca0091453c17e4ed",
            "f51f9006dc02a39840ab33e7f67b80a28273ef94553ac6020c2e02d6f2c1e279",
            "82a523ffc1adba248d9bfe160af77e90c536f5cb8e9636608ee6a0b16071e494",
            "bad43bb2a771961470e605a68f8f41465af3acf9d0f2724dd8fb16d1d52f3ad7",
            "0e0c80b20795e1601f5dbfcaaea8b810643ad0b4b066bf1f3bd3b0cbf2dd31e7",
        ),
        strict=True,
    )
)
REUSED = ("2026-11-24", "605598.SH")
ARCHIVE = {
    minute.ENDPOINT: "9119cd0f6a29e0be47fa5a4eada56b64b5b971bfefc45ae794709430a7857046",
    daily.BASIC: "dd7ddc2296df0dda558fd571fa8b7f28acbcedf60287e72ca7aa17eb70cd5b8d",
    "early": "6fca976361dcd79279029844726432da33fde00e7641a8b1fea98a4325b6093c",
}
FOLDER = minute_source.KIND + "/unit_review_v1"
FLAGS = dict(
    historical_only=True,
    replaces_minutes=False,
    research_ready=False,
    units_recovered=False,
    executable=False,
    full_day_admitted=False,
)


def root(settings, suffix):
    return within_root(settings.reports, FOLDER + "/" + suffix)


def archived(settings, reader):
    day, code = REUSED
    codes = ["300926.SZ", "301377.SZ", "605598.SH", "688089.SH"]
    result = {}
    for name, digest in ARCHIVE.items():
        ep = minute.ENDPOINT if name == "early" else name
        path = within_root(settings.raw, f"ifind/minute_random_sample/{day}/{ep}/receipts/{digest}.json")
        ref = dict(path=path.relative_to(settings.warehouse).as_posix(), sha256=digest)
        task = daily.request(day, codes, ep) if ep == daily.BASIC else minute.task(day, codes)
        if name == "early":
            task["query"].update(starttime=day + " 09:25:00", endtime=day + " 09:31:00")
            record = minute.tables(reader.json(ref), task)[code]
            if (
                record["time"] != [day + " 09:30", day + " 09:31"]
                or not all(minute._number(record["table"][k][0]) for k in ("volume", "amount"))
                or fingerprint([record["time"][0], float(record["table"]["volume"][0]),
                                float(record["table"]["amount"][0])])
                != "b0ee5506fc1dc7fd4ca66f2cdace56b8fa8c8df8cf1cd2c0e95ce963ff8e2b69"
            ):
                raise ValueError("unit_review_missing_auction_control")
        result[name] = dict(task=task, receipt=ref)
    return result


def tasks(groups):
    out = []
    for day, n in DAYS.items():
        codes = sorted(groups[day])
        if len(codes) != n or len(set(codes)) != n:
            raise ValueError("unit_review_incomplete_scope")
        for i in range(0, n, 100):
            part = codes[i : i + 100]
            fresh = [c for c in part if (day, c) != REUSED]
            out.append(
                [
                    daily.request(day, part, daily.MARKET),
                    daily.request(day, fresh, daily.BASIC),
                    minute.task(day, fresh),
                ]
            )
    hf = sum(b[-1]["upper"] for b in out)
    other = sum(t["upper"] for b in out for t in b[:2])
    if hf != 509 * 1440 or other != 3569 or other > 6000 or len(out) != 8:
        raise ValueError("unit_review_unsafe_budget")
    return out


def _partition(db, reader, doc):
    paths = {k: str(reader.file(doc["files"][k])) for k in ("plain", "post", "coverage")}
    day = doc["trade_date"]
    cur = db.execute(
        """select * from read_parquet(?,hive_partitioning=false)
        where adjustment='plain' and status='accepted' and not coalesce(shares_verified and cny_verified,false)
        order by stock_code""",
        [paths["coverage"]],
    )
    cols = [c[0] for c in cur.description]
    rows = [dict(zip(cols, v, strict=True)) for v in cur.fetchall()]
    items = {r["stock_code"]: r for r in rows}
    if len(rows) != len(items) or len(items) != DAYS[day]:
        raise ValueError("unit_review_coverage_count")
    for code, r in items.items():
        if (
            r["security_id"] != code
            or not code.endswith(".SH")
            or str(r["trade_date"]) != day
            or r["version"] != doc["version"]
            or r["identity_warning"] is not False
            or r["is_suspended"] is not False
            or not all(
                r[k] is True
                for k in ("batch_ok", "session_ok", "value_ok", "integral_volume", "units_verified")
            )
            or r["shares_verified"] is not False
            or r["cny_verified"] is not False
            or r["price_error"] != 0
            or not r["volume_error"] > 0
            or not r["amount_error"] > 1
            or r.get("opening_check")
        ):
            raise ValueError("unit_review_invalid_candidate")
    codes = list(items)
    sets = {}
    for mode in ("plain", "post"):
        df = db.execute(
            """select stock_code,security_id,trade_date,version,bar_time,adjustment,
                open,high,low,close,volume_native,amount_native,num_trades,volume_shares,amount_cny
              from read_parquet(?,hive_partitioning=false) where stock_code=any(?) order by stock_code,bar_time""",
            [paths[mode], codes],
        ).df()
        if (
            len(df) != len(codes) * 240
            or not df.security_id.eq(df.stock_code).all()
            or not df.version.eq(doc["version"]).all()
            or not df.adjustment.eq(mode).all()
            or not df[["volume_shares", "amount_cny"]].isna().all().all()
            or not df.trade_date.dt.strftime("%Y-%m-%d").eq(day).all()
        ):
            raise ValueError("unit_review_changed_formal_minutes")
        sets[mode] = {k: v for k, v in df.groupby("stock_code", sort=False)}
    return items, sets


def _day(settings, reader, db, entry):
    doc = reader.json(entry["source"])
    day = entry["day"]
    items, formal = _partition(db, reader, doc)
    src = doc["inputs"]["source"]
    reader.file(src["daily"])
    reader.file(src["identity"])
    daily_frame = minute_source.day_reference(settings, day, src).set_index("stock_code")
    codes = list(items)
    auction = dict(
        path=f"reports/{opening_auction.KIND}/manifests/{day}/{AUCTIONS[day]}.json", sha256=AUCTIONS[day]
    )
    auctions = store._auctions(db, reader, auction, day, codes)
    batches = {a: minute_opening.raw_stocks(db, reader, doc, a, codes) for a in ("plain", "post")}
    out = {}
    grid = minute_opening.session(day)
    for code, r in items.items():
        frozen = daily_frame.loc[code]
        a = auctions[code]
        if (
            frozen.security_id != code
            or frozen.identity_warning
            or frozen.is_suspended
            or not frozen.units_verified
            or frozen.volume_shares != r["day_shares"]
            or frozen.amount_cny != r["day_cny"]
            or any(frozen[k] != r["ref_" + k] for k in minute.PRICE)
            or a["security_id"] != code
            or a["status"] != "traded"
        ):
            raise ValueError("unit_review_daily_or_auction_mismatch")
        daily_quote = {k: r["ref_" + k] for k in minute.PRICE} | dict(
            volume=r["day_shares"], amt=r["day_cny"]
        )
        item = dict(
            stock_code=code,
            day=day,
            security_id=code,
            daily=daily_quote,
            auction=a,
            plain_minus_daily_volume_numeric=r["sum_vol"] - r["day_shares"],
            plain_minus_daily_amount_numeric=r["sum_amt"] - r["day_cny"],
            inputs={},
        )
        for adj in batches:
            raw, frame = batches[adj][code]
            actual = formal[adj][code]
            receipt = reader.json(raw)
            observed = datetime.fromisoformat(receipt["observed_at"])
            if (
                not minute_opening.valid_clock(frame, grid, code)
                or list(actual.bar_time) != list(grid)
                or not datetime.fromisoformat(day + "T15:00:00+08:00")
                <= observed
                <= datetime.fromisoformat(doc["published_at"])
            ):
                raise ValueError("unit_review_raw_clock_changed")
            original = frame[[*minute.FIELDS, "num_trades"]]
            published = actual[[*minute.PRICE, "volume_native", "amount_native", "num_trades"]]
            if not (original.to_numpy() == published.to_numpy()).all():
                raise ValueError("unit_review_raw_formal_mismatch")
            if adj == "plain" and (
                frame.volume.sum() != r["sum_vol"]
                or frame.amount.sum() != r["sum_amt"]
                or frame.num_trades.sum() != r["sum_trades"]
            ):
                raise ValueError("unit_review_changed_raw_totals")
            item["inputs"][adj] = dict(receipt=raw, observed_at=receipt["observed_at"], data=receipt["data"])
            item[adj] = original if adj == "plain" else original[["num_trades", "amount"]]
        out[code] = item
    return out, dict(
        day=day, source=entry["source"], version=doc["version"], auction=auction, daily=src["daily"]
    )


def load(settings):
    reader = PublicationReader(settings)
    scope, entries = bounds._sources(reader)
    selected = {e["day"]: e["unknown"] // 240 for e in entries if e["unknown"]}
    if scope["anchor"]["sha256"] != RANGE or len(entries) != 674 or selected != DAYS:
        raise ValueError("unit_review_unknown_frozen_scope")
    witness = dict(
        path=f"reports/{minute_source.KIND}/close_witness_v1/releases/{WITNESS}.json", sha256=WITNESS
    )
    excluded = {(r["day"], r["stock_code"]) for r in reader.json(witness)["rows"]}
    groups, pins = {}, []
    with memory_database(threads=1, memory_limit="640MB") as db:
        for e in entries:
            if e["day"] in DAYS:
                day = e["day"]
                groups[day], pin = _day(settings, reader, db, e)
                pins.append(pin)
    keys = [(d, c) for d in groups for c in groups[d]]
    if len(excluded) != 76 or excluded.intersection(keys) or REUSED not in keys:
        raise ValueError("unit_review_overlap")
    archive = archived(settings, reader)
    batches = tasks(groups)
    inputs = dict(
        anchor=scope["anchor"],
        scope_sha256=scope["source_hash"],
        witness=witness,
        partitions=pins,
        scope=DAYS,
        task_hash=fingerprint(batches),
        reused=archive,
    )
    return dict(reader=reader, inputs=inputs, batches=batches, groups=groups, archive=archive)
