"""Read the frozen ordinary-minute ledger. Never net amounts, shift labels or infer trades."""

from collections import defaultdict
from datetime import datetime

from . import minute_source as src, minute_intraday as hf, minute_opening as opening
from .infra.database import memory_database
from .infra.hashing import fingerprint

PARENT = {
    "path": "reports/stock_minute_v1/amount_bounds_v1/1b83b56fd6315bdd74726d582b3b15b7cb84e8463f1fa8151f0d4536ff6eaf51/manifest.json",
    "sha256": "8b6e746abf2705bbbc7325ba2d49e3852a0dbcf3abffe1007db541d703deae07",
}
MIN_FEN = 100_000_000
FLAGS = dict(
    historical_only=True,
    research_ready=False,
    replaces_minutes=False,
    executable=False,
    shifts_applied=False,
    admitted=0,
)


def _check(ok):
    if not ok:
        raise ValueError("large_gap_source_mismatch")


def _find(reader, db):
    obj = reader.json(PARENT)
    files = {}
    for entry in obj["parts"][:-1]:
        record = reader.json(entry["receipt"])
        _check(record["source"]["day"] == entry["name"] and record["stats"] == entry["stats"])
        files[entry["name"]] = (record["source"], str(reader.file(record["data"])))
    _check(obj["days"] == len(files) == 673 and obj["parts"][-1]["name"] == "supplement")
    result = db.execute(
        """select trade_date::varchar,stock_code,cast(bar_time as time)::varchar,
             low_fen,high_fen,shares,amount_fen,delta_fen,version
             from read_parquet(?, hive_partitioning=false) where shares>0 and abs(delta_fen)>=?
             order by trade_date,stock_code,bar_time""",
        [[v[1] for v in files.values()], MIN_FEN],
    ).fetchall()
    groups: defaultdict[str, dict] = defaultdict(dict)
    for day, code, t, lo, hi, n, gross, gap, version in result:
        _check(files[day][0]["version"] == version and code not in groups[day])
        groups[day][code] = dict(time=t, low_fen=lo, high_fen=hi, shares=n, amount_fen=gross, delta_fen=gap)
    _check(len(groups) == 12 and len(result) == 17 and len(groups[max(groups)]) == 1)
    return [(d, files[d][0], groups[d]) for d in sorted(groups, reverse=True)]


def _bar(row):
    n = int(row["volume"])
    gross = hf._cents(row["amount"])
    if n != row["volume"] or n < 0 or (not n and gross):
        raise ValueError("large_gap_invalid_quantity")
    if not n:
        return dict(
            low_fen=None,
            high_fen=None,
            shares=0,
            amount_fen=gross,
            delta_fen=None,
            display_low=float(row["low"]) if row["low"] is not None else None,
            display_high=float(row["high"]) if row["high"] is not None else None,
        )
    lo, hi = hf._cents(row["low"]), hf._cents(row["high"])
    _check(0 < lo <= hi)
    return dict(
        low_fen=lo, high_fen=hi, shares=n, amount_fen=gross, delta_fen=gross - min(max(gross, lo * n), hi * n)
    )


def _enclosures(window, grid, i):
    # A slot before lunch is not necessarily one minute before the next one.
    n, gross = window[1]["shares"], window[1]["amount_fen"]
    active = [b for b in window if b["shares"]]
    near = [
        b
        for j, b in enumerate(window, start=i - 1)
        if b["shares"] and abs((grid[j] - grid[i]).total_seconds()) <= 60
    ]
    shown = [
        (b["low_fen"], b["high_fen"])
        if b["shares"]
        else (hf._cents(b["display_low"]), hf._cents(b["display_high"]))
        for b in window
        if b["shares"] or (b["display_low"] and b["display_high"])
    ]

    def inside(rows):
        return min(b["low_fen"] for b in rows) * n <= gross <= max(b["high_fen"] for b in rows) * n

    return dict(
        in_display=min(a for a, _ in shown) * n <= gross <= max(b for _, b in shown) * n,
        in_three=inside(active),
        in_continuous=inside(near),
    )


def _day(reader, db, day, source, cases):
    doc = reader.json(source["source"])
    _check(doc["trade_date"] == day and doc["version"] == source["version"] == fingerprint(doc["inputs"]))
    daily = doc["inputs"]["source"]
    reader.file(daily["identity"])
    reader.file(daily["daily"])
    prices = src.day_reference(reader.settings, day, daily).set_index("stock_code")
    grid = opening.session(day)
    codes = sorted(cases)
    raw = {mode: opening.raw_stocks(db, reader, doc, mode, codes) for mode in ("plain", "post")}
    rows = []
    for code, case in cases.items():
        close = prices.loc[code]
        _check(
            close.security_id == code
            and not close.identity_warning
            and not close.is_suspended
            and close.units_verified
        )
        refs = {}
        for mode in raw:
            ref, frame = raw[mode][code]
            seen = datetime.fromisoformat(reader.json(ref)["observed_at"])
            _check(
                datetime.fromisoformat(day + "T15:00:00+08:00")
                <= seen
                <= datetime.fromisoformat(doc["published_at"])
                and opening.valid_clock(frame, grid, code)
            )
            refs[mode] = ref
        bars, post = (raw[m][code][1] for m in ("plain", "post"))
        i = list(grid.strftime("%H:%M:%S")).index(case["time"])
        _check(0 < i < 239)
        window = [_bar(bars.iloc[j]) for j in range(i - 1, i + 2)]
        target = window[1]
        _check(target | dict(time=case["time"]) == case)
        n, gross = target["shares"], target["amount_fen"]
        daily_gap = sum(hf._cents(v) for v in bars.amount) - hf._cents(close.amount_cny)
        _check(int(bars.volume.sum()) == bars.volume.sum() == close.volume_shares and abs(daily_gap) <= 100)
        rows.append(
            dict(
                day=day,
                code=code,
                index=i,
                raw=refs,
                source=source["source"],
                label=case["time"],
                window=window,
                daily_volume_equal=True,
                daily_amount_delta_fen=daily_gap,
                in_daily=hf._cents(close.low) * n <= gross <= hf._cents(close.high) * n,
                **_enclosures(window, grid, i),
                post_amount_equal=bool(bars.amount.eq(post.amount).all()),
                post_trades_equal=bool(bars.num_trades.eq(post.num_trades).all()),
            )
        )
    return rows


def load(reader):
    with memory_database(threads=2, memory_limit="768MB") as db:
        groups = _find(reader, db)
        rows = [r for entry in groups for r in _day(reader, db, *entry)]
    batches = [[hf.task(day, sorted(cases))] for day, _, cases in groups]
    _check(sum(b[0]["upper"] for b in batches) == 24480)
    return rows, batches


def compare(case, external):
    i = case["index"]
    _check(external["time"][i] == case["day"] + " " + case["label"][:5])
    bars = [_bar({k: external["table"][k][j] for k in hf.FIELDS}) for j in range(i - 1, i + 2)]
    first, second = case["window"][1], bars[1]
    return dict(
        window=bars,
        active=bool(second["shares"]),
        volume_equal=first["shares"] == second["shares"],
        range_equal=all(first[k] == second[k] for k in ("low_fen", "high_fen")),
        amount_difference_fen=first["amount_fen"] - second["amount_fen"],
        over_yuan=second["delta_fen"] is not None and abs(second["delta_fen"]) > 100,
        same_side=second["delta_fen"] is not None and first["delta_fen"] * second["delta_fen"] > 0,
        million=second["delta_fen"] is not None and abs(second["delta_fen"]) >= MIN_FEN,
    )


def audit(rows, batches, known):
    by_day = {b[0]["day"]: known.get(fingerprint(b[0])) for b in batches}
    details = []
    for row in rows:
        ext = by_day[row["day"]]
        addition = compare(row, ext["values"][row["code"]]) if ext else None
        details.append(row | dict(external=addition, receipt=ext["receipt"] if ext else None))
    observations = [r["external"] for r in details if r["external"]]
    counts = {
        k: sum(r[k] for r in rows)
        for k in (
            "daily_volume_equal",
            "in_daily",
            "in_display",
            "in_three",
            "in_continuous",
            "post_amount_equal",
            "post_trades_equal",
        )
    }
    second = {
        k: sum(r[k] for r in observations)
        for k in ("active", "volume_equal", "range_equal", "over_yuan", "same_side", "million")
    }
    return dict(
        rows=details,
        summary=dict(
            cases=len(rows),
            days=len(by_day),
            through=max(by_day),
            **counts,
            external=len(observations),
            amount_within_yuan=sum(abs(r["amount_difference_fen"]) <= 100 for r in observations),
            **second,
            **FLAGS,
        ),
    )
