"""Read local minute exceptions, retaining both official statuses. Never approve or patch a quote."""

from __future__ import annotations

from collections import Counter
from contextlib import nullcontext
from datetime import date, datetime
from math import isclose, isfinite
from pathlib import Path

import numpy as np

from . import minute_opening, minute_source
from .config import within_root
from .infra.artifacts import file_reference, json_new
from .infra.database import memory_database
from .infra.hashing import fingerprint, sha256
from .infra.locking import exclusive_file_lock
from .infra.publication import PublicationReader, write_object
from .minute_catalog import partitions
from .minute_quality import SUSPENDED
from .minute_release_policy import compatible_quality
from .minute_source import DAILY_POST, KIND, METHODS, PATHS, PRICE, day_reference, parameters

CONTRACT = "minute-conflicts-v1"
TOLERANCE = {"plain": 0.000001, "post": 0.000051}
CONFLICTS = {"daily_price_difference", "frozen_post_difference"}
OK = SUSPENDED | {"accepted"}
SIZES = ["volume", "amount", "num_trades"]


def _published_at(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("minute_conflict_naive_observation")
    return stamp


def _read_batch(db, reader, record, ref, receipt, method, chosen):
    """Minute responses are single-day, but the post OHLC reference may cover a month."""
    day = record["trade_date"]
    params, response = receipt["params"], receipt["response"]
    start = date.fromisoformat(params["start_date"]).isoformat()
    end = date.fromisoformat(params["end_date"]).isoformat()
    observed = _published_at(receipt["observed_at"])
    close = datetime.fromisoformat(day + "T15:00:00+08:00")
    if (receipt["method"] != method or not start <= day <= end
            or params != parameters(method, params["symbol"], start, end)
            or not close <= observed <= _published_at(record["published_at"])
            or response["http_status"] != 200 or not response["endpoint"].endswith(PATHS[method])
            or str(response.get("sdk_code")) not in ("None", "0", "200")
            or receipt.get("missing_fields") or receipt["metrics"]["http_calls"] != 1):
        raise ValueError("minute_conflict_receipt_scope:" + day)
    wire = reader.file(receipt["wire"])
    path = reader.file(receipt["data"])
    size = wire.stat().st_size
    if (size != receipt["wire_bytes"] or size != receipt["metrics"]["response_body_bytes"]
            or str(response.get("content_length")) not in ("None", str(size))
            or (wire.suffix == ".parquet" and receipt["data"] != receipt["wire"])):
        raise ValueError("minute_conflict_receipt_bytes:" + day)
    # Check membership and declared size before filtering to specific symbols.
    valid_date = """and strftime(try_strptime("date",'%Y%m%d'),'%Y%m%d')="date" """ if start != end else ""
    n, bad = db.execute(
        f"""select count(*), countif((symbol=any(?) and "date" between ? and ? {valid_date}) is not true)
           from read_parquet(?,hive_partitioning=false)""",
        [params["symbol"], params["start_date"], params["end_date"], str(path)],
    ).fetchone()
    if bad or n != receipt["rows"]:
        raise ValueError("minute_conflict_bad_batch:" + day)
    evidence = dict(receipt=ref, observed_at=receipt["observed_at"], data=receipt["data"])
    if not n:
        return evidence, {}
    # Older receipts lacked missing_fields. Bind every required field explicitly for all versions.
    columns = ",".join('"' + k + '"' for k in params["fields"])
    order = "symbol" if method == DAILY_POST else "symbol,datetime"
    frame = db.execute(
        f"""select {columns} from read_parquet(?,hive_partitioning=false)
            where symbol=any(?) and "date"=? order by {order}""",
        [str(path), sorted(chosen), day.replace("-", "")],
    ).df()
    return evidence, {k: g.reset_index(drop=True) for k, g in frame.groupby("symbol", sort=False)}


def _sources(db, reader, record, codes):
    inputs = record["inputs"]
    batches = {a: (method, inputs["raw"][a]) for a, method in METHODS.items()}
    batches["daily_post"] = (DAILY_POST, inputs["daily_post"])
    result = {}
    for key, (method, refs) in batches.items():
        selected = result[key] = {}
        for ref in refs:
            receipt = reader.json(ref)
            chosen = codes.intersection(receipt["params"]["symbol"])
            if not chosen:
                continue
            if chosen.intersection(selected):
                raise ValueError("minute_conflict_duplicate_receipt:" + key)
            evidence, rows = _read_batch(db, reader, record, ref, receipt, method, chosen)
            for code in chosen:
                selected[code] = (evidence, rows.get(code))
    return result


def _coverage(db, reader, part):
    day = part["day"]
    record = reader.json(part["ref"])
    inputs = record["inputs"]
    if (record["trade_date"] != day or inputs["day"] != day or not compatible_quality(record)
            or not part["version"] == record["version"] == fingerprint(inputs)
            or part["statistics"] != record["statistics"]):
        raise ValueError("minute_conflict_manifest_mismatch:" + day)
    source = inputs["source"]
    if (source["kind"] not in {"history", "closing"}
            or (source["kind"] == "history" and (day not in source["calendar"]
                                                 or source["daily"] != source["identity"]))):
        raise ValueError("minute_conflict_wrong_reference_day:" + day)
    proof = inputs.get("opening_review")
    if proof:
        parent = reader.json(proof["parent"])
        if (parent["trade_date"] != day or parent["version"] != fingerprint(parent["inputs"])
                or parent["inputs"] != {k: v for k, v in inputs.items() if k != "opening_review"}):
            raise ValueError("minute_conflict_wrong_review_parent:" + day)
        reader.file(proof["comparison"])
    path = str(reader.file(record["files"]["coverage"]))
    expected = record["statistics"]["plain"]["expected"]
    # Count by stock code, with a separate identity check. Do not drop a row with unknown ID.
    n, ids, bad = db.execute(
        """select count(*),count(distinct stock_code),countif(
              (n=2 and a=2 and identities=1 and ok) is not true)
           from (select stock_code,count(*) n,count(distinct adjustment) a,
                 count(distinct coalesce(security_id, '')) identities,
                 bool_and(coalesce(trade_date=? and version=? and frequency='1m' and
                     adjustment in ('plain','post') and status is not null,false)) ok
                 from read_parquet(?,hive_partitioning=false) group by stock_code)""",
        [day, part["version"], path],
    ).fetchone()
    if bad or not n == ids == expected or not expected:
        raise ValueError("minute_conflict_coverage_keys:" + day)
    counts = {a: {} for a in METHODS}
    for a, status, count in db.execute(
        "select adjustment,status,count(*) from read_parquet(?,hive_partitioning=false) group by 1,2",
        [path],
    ).fetchall():
        counts[a][status] = count
    for a, values in counts.items():
        stats = record["statistics"][a]
        if (values != stats["coverage"] or expected != stats["expected"]
                or stats["securities"] != values.get("accepted", 0)
                or stats["rows"] != 240 * stats["securities"]):
            raise ValueError("minute_conflict_coverage_totals:" + day)
    cursor = db.execute(
        """select * from read_parquet(?,hive_partitioning=false)
           qualify bool_or(not (status=any(?))) over (partition by stock_code)
           order by stock_code,adjustment""",
        [path, sorted(OK)],
    )
    names = [c[0] for c in cursor.description]
    pairs = {}
    for row in cursor.fetchall():
        item = dict(zip(names, row))
        pairs.setdefault(item["stock_code"], {})[item["adjustment"]] = item
    return record, pairs


def _number(value):
    return float(value) if value is not None and isfinite(value) else None


def _ohlc(row, prefix=""):
    return {k: _number(row[prefix + k]) for k in PRICE}


def _summary_prices(bars):
    return dict(open=float(bars.open.iloc[0]), high=float(bars.high.max()),
                low=float(bars.low.min()), close=float(bars.close.iloc[-1]))


def _different(prices, reference, tol):
    return [k for k, v in reference.items()
            if v is None or prices[k] is None or abs(prices[k] - v) > tol]


def _inspect(item, source, grid, daily, frozen):
    """Remeasure only the selected raw minutes. A diagnostic aggregation is never a bar edit."""
    a = item["adjustment"]
    evidence, bars = source
    reasons = []
    tol = TOLERANCE[a]
    original = _ohlc(item, "m_")
    result = dict(status=item["status"], source=evidence, tolerance=tol,
                  coverage_rows=item["n"], original_ohlc=original, daily_ohlc=daily,
                  price_error=_number(item["price_error"]), reasons=reasons)
    if a == "post":
        result["frozen_open_close"] = frozen
    if item.get("opening_check"):
        result["existing_review"] = dict(method=item["opening_check"], daily_trades=item["ifind_daily_trades"],
                                         amount_basis=item["ifind_amount_basis"])
    if item["status"] not in CONFLICTS | {"accepted"}:
        reasons.append(item["status"])
    if (item["identity_warning"] is not False or item["is_suspended"] is not False
            or not item["security_id"] or item["request_failed"] is not False
            or item["invalid_schema"] is not False or not item["direct_ok"]
            or not item["batch_ok"] or not item["session_ok"] or not item["value_ok"]
            or item["n"] != 240 or item["n_times"] != 240
            or item["first_time"] != grid[0] or item["last_time"] != grid[-1]):
        reasons.append("original_source_quality")
    if daily is None or any(v is None or v <= 0 for v in daily.values()):
        reasons.append("missing_daily_reference")
    elif daily["low"] > min(daily["open"], daily["close"]) or daily["high"] < max(daily["open"], daily["close"]):
        reasons.append("invalid_daily_ohlc")
    elif _different(_ohlc(item, "ref_"), daily, 0):
        reasons.append("coverage_daily_reference_changed")
    if a == "post" and (any(v is None or v <= 0 for v in frozen.values())
                        or any(item["frozen_" + k + "_post"] != v for k, v in frozen.items())):
        reasons.append("invalid_frozen_post")
    if bars is None:
        reasons.append("missing_minute_rows" if evidence else "missing_minute_receipt")
        return result
    result["raw_rows"] = len(bars)
    if not minute_opening.valid_clock(bars, grid, item["stock_code"]):
        reasons.append("invalid_minutes")
        return result
    raw = bars[PRICE + SIZES].to_numpy(dtype=float)
    op, hi, lo, cl, vol, amt, trades = raw.T
    if (not np.isfinite(raw).all() or (lo <= 0).any() or (lo > np.minimum(op, cl)).any()
            or (hi < np.maximum(op, cl)).any() or (np.trunc(trades) != trades).any()):
        reasons.append("invalid_bar_values")
        return result
    active = (raw[:, 4:] > 0).all(axis=1)
    quiet = (raw[:, 4:] == 0).all(axis=1)
    if not (active | quiet).all() or not active.any():
        reasons.append("inconsistent_activity")
        return result
    first = int(np.argmax(active))
    if first and not (raw[:first, :4] == op[0]).all():
        reasons.append("inconsistent_leading_quotes")
    sums = dict(sum_vol=float(vol.sum()), sum_amt=float(amt.sum()), sum_trades=int(trades.sum()))
    if (any(item[k] is None or not isclose(v, item[k], rel_tol=1e-12, abs_tol=1e-6)
            for k, v in sums.items()) or _different(_summary_prices(bars), original, 0)):
        reasons.append("coverage_raw_mismatch")
    if a == "plain":
        result["volume_error"] = _number(item["volume_error"])
        result["amount_error"] = _number(item["amount_error"])
        result["shares_verified"] = item["shares_verified"]
        result["cny_verified"] = item["cny_verified"]
        if (not item["units_verified"] or not item["shares_verified"] or not item["cny_verified"]
                or not item["integral_volume"] or (vol != np.trunc(vol)).any()
                or _number(item["day_shares"]) is None or _number(item["day_cny"]) is None
                or abs(sums["sum_vol"] - item["day_shares"]) > 1e-6
                or abs(sums["sum_amt"] - item["day_cny"]) > 1):
            reasons.append("daily_quantity_difference")
        if item.get("opening_check") and item.get("ifind_daily_trades") != sums["sum_trades"]:
            reasons.append("existing_daily_trades_difference")
    # 不把后复权原始量当成股数。按有成交的分钟重算日四价，空分钟显示价仍在原件中。
    traded = _summary_prices(bars.loc[active])
    suffix = _summary_prices(bars.iloc[first:])
    if _different(suffix, traded, 0):
        reasons.append("later_empty_quotes_affect_ohlc")
    result.update(sums, leading_empty_minutes=first, first_traded_at=str(bars.datetime.iloc[first]),
                  suffix_ohlc=suffix,
                  last_traded_at=str(bars.loc[active, "datetime"].iloc[-1]), traded_ohlc=traded,
                  delta={k: traded[k] - v if v is not None else None for k, v in original.items()})
    if daily is not None:
        before = _different(original, daily, tol)
        expected_status = "daily_price_difference" if before else "accepted"
        after = _different(traded, daily, tol)
        if a == "post":
            if not before and _different(original, frozen, tol):
                expected_status = "frozen_post_difference"
            before = sorted(set(before + _different(original, frozen, tol)))
            after = sorted(set(after + _different(traded, frozen, tol)))
        result.update(original_differences=before, remaining_differences=after)
        if after:
            reasons.append("traded_ohlc_difference")
        if item["status"] != expected_status and not (a == "plain" and item["status"] == "accepted"
                                                      and item.get("opening_check")):
            reasons.append("original_status_not_reproduced")
        if item["status"] in CONFLICTS and (not first or "open" not in before):
            reasons.append("not_an_empty_opening")
    return result


def _pair(pair, sources, grid, reference):
    plain = pair["plain"]
    code = plain["stock_code"]
    records = {k: values.get(code, (None, None)) for k, values in sources.items()}
    post_receipt, post_day = records["daily_post"]
    daily_post = _ohlc(post_day.iloc[0]) if post_day is not None and len(post_day) == 1 else None
    frozen = {k: _number(reference[k + "_post"]) for k in ("open", "close")}
    review = {
        a: _inspect(item, records[a], grid, _ohlc(reference) if a == "plain" else daily_post, frozen)
        for a, item in pair.items()
    }
    reasons = [a + "." + why for a, row in review.items() for why in row["reasons"]]
    if (reference["identity_warning"] or reference["is_suspended"]
            or reference["security_id"] != plain["security_id"] or not reference["units_verified"]
            or reference["volume_shares"] != plain["day_shares"] or reference["amount_cny"] != plain["day_cny"]):
        reasons.append("frozen_identity_or_quantities")
    counts = amounts = None
    first_difference = None
    if all("traded_ohlc" in v for v in review.values()):
        bars, post = (records[a][1] for a in METHODS)
        counts = int((bars.num_trades != post.num_trades).sum())
        amounts = int((bars.amount != post.amount).sum())
        if counts or amounts:
            ix = int(((bars.num_trades != post.num_trades) | (bars.amount != post.amount)).idxmax())
            first_difference = dict(
                bar_time=str(bars.datetime.iloc[ix]),
                **{a: {k: float(records[a][1][k].iloc[ix]) for k in SIZES} for a in METHODS},
            )
        if counts:
            reasons.append("minute_trade_counts_differ")
        if amounts:
            reasons.append("native_minute_amounts_differ")
    conflicts = [a for a, d in review.items() if d["status"] in CONFLICTS]
    if not conflicts:
        category = "other_gap"
    elif any("close" in row.get("original_differences", ()) or
             "close" in row.get("remaining_differences", ()) for row in review.values()):
        category = "close_difference"
    elif not reasons:
        category = "leading_empty_quotes"
    else:
        category = "other_difference"
    # 只给出经两种重算相互验证的日四价候选。不转正、不回填分钟、不替换已复核的普通线。
    candidate = category == "leading_empty_quotes"
    return dict(trade_date=grid[0].date().isoformat(), stock_code=code, security_id=plain["security_id"],
                category=category, reasons=reasons, price_conflicts=conflicts,
                decision="needs_independent_review" if candidate else "quarantined",
                suggested_daily_ohlc={a: review[a]["traded_ohlc"] for a in conflicts} if candidate else None,
                raw_minute_count_differences=counts, raw_minute_amount_differences=amounts,
                first_count_or_amount_difference=first_difference,
                daily_shares=_number(plain["day_shares"]), daily_cny=_number(plain["day_cny"]),
                daily_post_receipt=post_receipt, adjustments=review)


def _measure_day(settings, db, reader, part):
    record, pairs = _coverage(db, reader, part)
    inputs = record["inputs"]
    source = inputs["source"]
    rows = []
    if pairs:
        day = part["day"]
        grid = minute_opening.session(day)
        reader.file(source["daily"])
        reader.file(source["identity"])
        frame = day_reference(settings, day, source)
        if len(frame) != part["statistics"]["plain"]["expected"] or not pairs.keys() <= set(frame.stock_code):
            raise ValueError("minute_conflict_frozen_universe:" + day)
        daily = frame.set_index("stock_code").loc[list(pairs)].to_dict("index")
        sources = _sources(db, reader, record, set(pairs))
        for code, pair in pairs.items():
            reviewed = bool(pair["plain"].get("opening_check"))
            if reviewed != (code in (inputs.get("opening_review") or {}).get("codes", [])):
                raise ValueError("minute_conflict_review_membership:" + day)
            rows.append(_pair(pair, sources, grid, daily[code]))
    return dict(coverage=record["files"]["coverage"], frozen_daily=source["daily"],
                identity=source["identity"], quality_sha256=inputs["quality_sha256"],
                published_at=record["published_at"], opening_review=inputs.get("opening_review"), rows=rows)


def _summary(parts, rows):
    expected = sum(p["statistics"]["plain"]["expected"] for p in parts)
    prices = sum(bool(r["price_conflicts"]) for r in rows)
    adjustment = {}
    for a in METHODS:
        statuses = Counter()
        for p in parts:
            statuses.update(p["statistics"][a]["coverage"])
        selected = Counter(r["adjustments"][a]["status"] for r in rows)
        if (sum(statuses.values()) != expected or
                {k: v for k, v in statuses.items() if k not in OK} !=
                {k: v for k, v in selected.items() if k not in OK}):
            raise ValueError("minute_conflict_missing_status:" + a)
        n = sum(statuses[k] for k in CONFLICTS)
        adjustment[a] = dict(coverage=dict(statuses), price_conflicts=n, price_ratio=n / expected)
    categories = Counter(r["category"] for r in rows)
    return dict(security_days=expected, price_conflicts=prices, price_ratio=prices / expected,
                affected=len(rows), affected_ratio=len(rows) / expected, adjustments=adjustment,
                categories=dict(categories), category_ratios={k: v / expected for k, v in categories.items()},
                decisions=dict(Counter(r["decision"] for r in rows)),
                reason_counts=dict(Counter(why for r in rows for why in r["reasons"])))


def _signature(path):
    stat = path.stat()
    return [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino]


def _pins(reader):
    # 快照只用于续跑时识别是否要重新计算 SHA-256，首次逐件核对哈希。
    pins = []
    for path, ref in tuple(reader.inputs.items()):
        signature = _signature(path)
        reader.file(ref)
        pins.append(dict(path=ref["path"], sha256=ref["sha256"], signature=signature))
    return pins


def _read_day(settings, reader, path, inputs, part, *, resume=False):
    ref = file_reference(settings, path)
    doc = reader.json(ref)
    digest = doc.pop("payload_sha256")
    if (digest != fingerprint(doc) or doc["inputs"] != inputs
            or doc["version"] != fingerprint(inputs) or doc["research_ready"] is not False
            or doc["summary"] != _summary([part], doc["evidence"]["rows"])):
        raise ValueError("minute_conflict_invalid_checkpoint:" + part["day"])
    if resume:
        for pin in doc["pins"]:
            target = within_root(settings.warehouse, pin["path"])
            if pin["signature"] != _signature(target):
                reader.file(pin)
    return ref, doc["evidence"]["rows"]


def audit(settings, start, through, *, write=False, max_days=None, details=False):
    """Audit registered partitions only. Each complete day is its own restartable, immutable version."""
    if (date.fromisoformat(start).isoformat() != start or date.fromisoformat(through).isoformat() != through
            or through < start or (max_days is not None and max_days < 1)):
        raise ValueError("invalid_minute_conflict_scope")
    root = within_root(settings.reports, KIND + "/conflicts_v1")
    rules = {Path(p).name: sha256(p) for p in (__file__, minute_source.__file__, minute_opening.__file__)}
    with (exclusive_file_lock(within_root(root, "writer.lock")) if write else nullcontext()), memory_database() as db:
        parts = list(reversed(partitions(settings, start, through)))
        if not parts:
            raise ValueError("no_registered_minute_partitions")
        days, rows = [], []
        measured = 0
        for part in parts:
            reader = PublicationReader(settings)
            day = part["day"]
            inputs = dict(contract=CONTRACT, rules=rules, day=day,
                          source=part["ref"], source_version=part["version"])
            version = fingerprint(inputs)
            path = within_root(root, f"{day[:7]}/{day}/{version}/manifest.json")
            ref = None
            if write and path.is_file():
                # A resumed checkpoint attests to the original review, not a new raw-file scan.
                source = reader.json(part["ref"])
                if (not compatible_quality(source) or source["statistics"] != part["statistics"]
                        or source["version"] != part["version"] or source["trade_date"] != day):
                    raise ValueError("minute_conflict_changed_source:" + day)
                ref, items = _read_day(settings, reader, path, inputs, part, resume=True)
            else:
                if max_days is not None and measured >= max_days:
                    break
                evidence = _measure_day(settings, db, reader, part)
                items = evidence["rows"]
                measured += 1
                if write:
                    doc = dict(inputs=inputs, version=version, research_ready=False, pins=_pins(reader),
                               evidence=evidence, summary=_summary([part], items))
                    json_new(path, doc | dict(payload_sha256=fingerprint(doc)))
                    ref, items = _read_day(settings, reader, path, inputs, part)
            days.append(dict(day=day, source=part["ref"], version=version, manifest=ref))
            rows.extend(items)
        if parts != list(reversed(partitions(settings, start, through))):
            raise ValueError("minute_conflict_catalog_changed")
        result = dict(contract=CONTRACT, start=start, through=through, registered_only=True,
                      registered_days=len(parts), reviewed_days=len(days), research_ready=False,
                      next_day=parts[len(days)]["day"] if len(days) < len(parts) else None,
                      summary=_summary(parts[:len(days)], rows), days=days)
        if write:
            result["report"] = write_object(settings, within_root(root, "ranges"), result)
        result.update(measured_days=measured, reused_days=len(days) - measured)
        if details:
            result["rows"] = rows
        return result
