"""逐日复算龙虎榜回执，按原事件键检查可供事后描述的明细。只读，不改正式质量状态。"""

from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from math import isfinite
from pathlib import Path

from .datasets.lhb import manifest_refs, monthly, query
from .infra.database import memory_database
from .infra.hashing import fingerprint, sha256
from .infra.publication import PublicationReader
from .lhb_collect import START, plan, universe
from .lhb_daily import CUMULATIVE_TYPES, _classified, acceptance
from .lhb_quality import SCHEMAS, quality_day
from .lhb_recheck import merge_supplements
from .lhb_source import DETAIL, LIST, parameters, read_frame


RULE = "lhb-history-review-v1"
COMPLETE = {"ranked_complete", "categories_complete"}
RANKS = Counter((side, rank) for side in ("buy", "sell") for rank in range(1, 6))
PAIRS = {"GCC12": "G0C15", "LCC12": "L0C15"}


def _replay(settings, db, reader, day, spec):
    """按发布时的名单与分批顺序重跑，不调用采集器或读取会变化的 latest 指针。"""
    pool = universe(settings, db, day, spec["universe"])
    frames, receipts, evidence = {}, {}, {}
    extra = spec.get("supplements", {})
    if set(spec["receipts"]) != {LIST, DETAIL} or set(extra) - {LIST, DETAIL}:
        raise ValueError("lhb_review_wrong_methods")
    for method, ref in spec["receipts"].items():
        rec = reader.json(ref)
        if rec["method"] != method or rec["params"] != parameters(method, day):
            raise ValueError("lhb_review_wrong_receipt")
        reader.file(rec["wire"])
        if rec.get("evidence"):
            cross = reader.json(rec["evidence"])
            if cross["day"] != day or not cross["inputs"]:
                raise ValueError("lhb_review_wrong_evidence")
            for source in cross["inputs"].values():
                reader.file(source)
            evidence[rec["evidence"]["sha256"]] = len(cross["inputs"])
        frames[method], merged = merge_supplements(
            settings, db, read_frame(settings, rec, db), ref, rec, extra.get(method, [])
        )
        receipts[method] = ref, merged
    return quality_day(day, pool, frames, receipts), evidence


def _rows(table, rows):
    # 正式查询返回 DATE 和 UTC 字符串，回放为 ISO 日期和带时区的接收时间。
    out = Counter()
    for row in rows:
        item = row.copy()
        for key in ("trade_date", "start_date", "end_date"):
            if isinstance(item.get(key), date):
                item[key] = item[key].isoformat()
        if item.get("received_at"):
            item["received_at"] = datetime.fromisoformat(item["received_at"])
        out[tuple(item[key] for key in SCHEMAS[table])] += 1
    return out


def _verified_days(settings, refs, first, last):
    reader = PublicationReader(settings)
    with memory_database(threads=1) as db:
        for month, ref in sorted(refs.items()):
            doc = monthly(settings, {month: ref})[month]
            # 每次只取一个月，保留主键冲突、同名不同排名及空值。
            materialized = query(settings, first=first, last=last, refs={month: ref})
            grouped = defaultdict(lambda: defaultdict(list))
            for table in SCHEMAS:
                for row in materialized[table.removeprefix("lhb_")]:
                    grouped[str(row["trade_date"])][table].append(row)
            days = {d for d in doc["days"] if first <= d <= last}
            if set(grouped) != days:
                raise ValueError("lhb_review_unexpected_dates")
            for day in sorted(days):
                spec = doc["days"][day]
                replay, evidence = _replay(settings, db, reader, day, spec)
                for table in SCHEMAS:
                    if _rows(table, replay[table]) != _rows(table, grouped[day][table]):
                        raise ValueError(f"lhb_review_replay_mismatch {day} {table}")
                yield day, spec, replay, evidence


def _status(event, rows):
    if not event["event_id"] or not event["security_id"] or event["quality"] != "ok":
        return "invalid_event"
    if not rows:
        return "no_exact_detail"
    if any(r["quality"] != "ok" for r in rows):
        return "invalid_detail"
    if event["type"] in CUMULATIVE_TYPES:
        return "categories_complete" if _classified(event, rows) else "categories_incomplete"
    if any(r["row_kind"] != "ranked_seat" or not (r["agency"] or "").strip() for r in rows):
        return "invalid_detail"
    for row in rows:
        value = row["b_value"] if row["side"] == "buy" else row["s_value"]
        if value is None or not isfinite(value) or value < 0:
            return "ranked_amount_missing"
    ranks = Counter((r["side"], r["rank"]) for r in rows)
    if ranks == RANKS:
        return "ranked_complete"
    if ranks - RANKS:
        return "invalid_ranks"
    # 融资买入或融券卖出在现有数据中可能只列一边，单列待核，不自行认定其披露规则。
    side = {"VB050": "buy", "VM050": "sell"}.get(event["type"])
    return "one_sided_margin" if side and all(r["side"] == side for r in rows) else "partial_ranks"


def _rounded_pair(event, others):
    """只列量额取整相符的核查线索，不认定事件等价，也不借用另一事件的席位。"""
    if event["type"] not in PAIRS or not event["stock_code"].endswith(".SZ"):
        return None
    matches = [
        other for other in others
        if other["type"] == PAIRS[event["type"]] and other["quality"] == "ok"
        and all(other[k] == event[k] for k in ("security_id", "start_date", "end_date"))
    ]
    if len(matches) != 1:
        return None
    candidate = matches[0]
    result = {"event_id": candidate["event_id"], "type": candidate["type"]}
    for k in ("amount", "volume"):
        value, other = event[k], candidate[k]
        if value is None or other is None or not (isfinite(value) and isfinite(other)):
            return None
        if Decimal(str(value)).quantize(Decimal("1E4"), rounding=ROUND_HALF_UP) != Decimal(str(other)):
            return None
        result[k] = dict(original=value, candidate=other, difference=other - value)
    return result


def classify_day(events, seats):
    """保留所有事件、占位及游离行。仅接受按原键匹配并具有完整方向名次或五类统计的组。"""
    by_stock, linked, unlinked = defaultdict(list), defaultdict(list), []
    for event in events:
        by_stock[event["trade_date"], event["stock_code"]].append(event)
    for row in seats:
        if row["event_match"] == "matched" and row["event_id"]:
            linked[row["event_id"]].append(row)
        else:
            unlinked.append(row)
    output = []
    for event in events:
        group = linked.pop(event["event_id"], [])
        if any(row[k] != event[k] for row in group
               for k in ("trade_date", "stock_code", "security_id", "type", "reason")):
            raise ValueError("lhb_review_wrong_link")
        placeholders = [r for r in group if r["row_kind"] == "source_placeholder"]
        actual = [r for r in group if r["row_kind"] != "source_placeholder"]
        status = _status(event, actual)
        item = dict(event=event, status=status, placeholders=placeholders, details=actual)
        if status == "no_exact_detail":
            pair = _rounded_pair(event, by_stock[event["trade_date"], event["stock_code"]])
            conflicts = [
                row for row in unlinked if row["event_match"] == "no_matching_event"
                and row["type"] != event["type"]
                and all(row[k] == event[k] for k in ("trade_date", "stock_code", "security_id", "reason"))
            ]
            if pair:
                item.update(status="possible_rounded_duplicate", candidate=pair)
            elif conflicts:
                item.update(status="type_conflict", other_types=sorted({r["type"] for r in conflicts}))
        output.append(item)
    if linked:
        raise ValueError("lhb_review_orphan_link")
    return output, unlinked


def _references(rows):
    refs = defaultdict(list)
    for row in rows:
        refs[row["raw_receipt_sha256"]].append(row["source_row"])
    return dict(refs)


def _issue(item, statuses):
    event = item["event"]
    record = {k: event[k] for k in (
        "trade_date", "stock_code", "security_id", "type", "reason", "event_id", "start_date", "end_date",
        "raw_receipt_sha256", "source_row", "quality",
    )}
    record.update(status=item["status"], placeholder_refs=_references(item["placeholders"]),
                  detail_refs=_references(item["details"]))
    if "candidate" in item:
        pair = item["candidate"]
        record["candidate"] = dict(pair, status=statuses[pair["event_id"]])
    if "other_types" in item:
        record["other_types"] = item["other_types"]
    record["ranks"] = {
        side: sorted(r["rank"] for r in item["details"] if r["side"] == side and r["rank"] is not None)
        for side in ("buy", "sell", "cum")
    }
    return record


def _stats(values, total):
    return {
        state: dict(count=len(days), denominator=total, share=len(days) / total if total else None,
                    days=len(set(days)), first=min(days), last=max(days))
        for state, days in sorted(values.items())
    }


def review(settings, *, last, first=START, detail=False):
    """按冻结交易日核查选定月份版本。没有历史可得时点证明，不提供盘前准入。"""
    first, last = (date.fromisoformat(x).isoformat() for x in (first, last))
    expected = plan(settings, first, last)["days"]
    refs = manifest_refs(settings, first, last)
    selected = fingerprint(refs)
    code = {name: sha256(Path(__file__).with_name(name)) for name in (
        "lhb_history_review.py", "lhb_quality.py", "lhb_recheck.py", "lhb_daily.py",
    )}
    version = fingerprint(dict(rule=RULE, first=first, last=last, manifests=selected,
                               calendar=sorted(expected), implementation=code))
    event_states, placeholder_states, day_states = (defaultdict(list) for _ in range(3))
    coverage, unlinked, row_kinds, counts = Counter(), Counter(), Counter(), Counter()
    seen, corroborated, issues, orphans, by_day = set(), {}, [], [], {}
    for day, spec, replay, evidence in _verified_days(settings, refs, first, last):
        if day in seen or day not in expected:
            raise ValueError("lhb_review_outside_calendar")
        seen.add(day)
        events, seats, cov = (replay[k] for k in ("lhb_events", "lhb_seats", "lhb_coverage"))
        counts.update(events=len(events), details=len(seats), interface_days=len(cov),
                      receipts=len(cov) + sum(map(len, spec.get("supplements", {}).values())),
                      available_at=sum(r["available_at"] is not None for r in events + seats))
        if evidence:
            corroborated[day] = evidence
        state = acceptance(cov, events, seats)
        day_states[state].append(day)
        for c in cov:
            coverage[c["method"], c["state"]] += 1
            counts[c["method"] + "_primary_empty"] += int(c["primary_rows"] == 0)
            counts[c["method"] + "_added"] += c["supplement_rows"]
            counts["supplement_conflicts"] += c["supplement_conflicts"]
        row_kinds.update(r["row_kind"] for r in seats)
        reviewed, unmatched = classify_day(events, seats)
        unlinked.update(r["event_match"] for r in unmatched)
        statuses = {item["event"]["event_id"]: item["status"] for item in reviewed}
        unresolved = 0
        for item in reviewed:
            status = item["status"]
            placeholders = len(item["placeholders"])
            event_states[status].append(day)
            if placeholders:
                placeholder_states[status].extend([day] * placeholders)
            if status not in COMPLETE:
                unresolved += 1
            if "candidate" in item:
                counts["paired_with_full_ranks"] += int(statuses[item["candidate"]["event_id"]] == "ranked_complete")
            if detail and (status not in COMPLETE or placeholders):
                issues.append(_issue(item, statuses))
        counts["unresolved_events"] += unresolved
        counts["days_with_unresolved_events"] += int(unresolved > 0)
        if detail:
            orphans.extend(unmatched)
            by_day[day] = dict(strict=state, events=len(events), details=len(seats), unresolved=unresolved,
                               interfaces=cov, supplements=spec.get("supplements", {}))
    if manifest_refs(settings, first, last) != refs:
        raise ValueError("lhb_review_release_changed")
    missing = sorted(set(expected) - seen)
    if missing:
        day_states["unpublished"] = missing
    report = dict(
        rule=RULE, version=version, first=first, last=last, manifest_set_sha256=selected,
        expected_sessions=len(expected), sessions=len(seen), missing=missing, months=len(refs),
        counts=dict(counts), row_kinds=dict(row_kinds), unmatched=dict(unlinked),
        events=_stats(event_states, counts["events"]),
        placeholders=_stats(placeholder_states, row_kinds["source_placeholder"]),
        strict_days=_stats(day_states, len(expected)),
        interfaces={m: {state: n for (method, state), n in coverage.items() if method == m} for m in (LIST, DETAIL)},
        reconciliation_inputs=corroborated, preopen_eligible=False, scope="retrospective_structure_only",
    )
    if detail:
        report.update(manifests=refs, implementation=code, days=by_day, exceptions=issues, unlinked_rows=orphans)
    return report
