"""盘后巡检。交易日缺分区、供应商缺值与停牌按不同口径统计。"""
from collections import Counter
import json

from . import data_api, minute_acceptance, minute_catalog, opening_auction
from .minute_quality import SUSPENDED
from .infra.publication import PublicationReader
from .workbench_calendar_coverage import DOMAINS, calendar_coverage
from .workbench_stock_coverage import audit_stock_day

KIND = "after_close_audit_v1"
MEMBERS = ("block_members", "index_members")
RETRY = "待补采"
CONFLICT = "来源冲突"
PROVIDER = "供应商缺项"
HALT = "已确认停牌"
EXPLAINED = "已有空值依据"


def latest(settings):
    path = settings.reports / KIND / "current.json"
    if not path.exists():
        return {}
    report = PublicationReader(settings).json(json.loads(path.read_bytes()))
    if report["kind"] != KIND:
        raise ValueError("after_close_audit_version")
    return report


def note(day, domain, reason, category=RETRY, count=1, codes=()):
    return dict(day=day, domain=domain, category=category, reason=reason, count=count, codes=sorted(set(codes)))


def calendar_gaps(settings, now):
    result = {key: dict(expected=0, registered=0, absent=[], unknown=[]) for key in DOMAINS}
    for year in range(2012, now.year + 1):
        for _ in range(3):
            view = calendar_coverage(settings, year, now=now)
            if not any("发布版本已更新" in issue for issue in view["issues"]):
                break
        for key, months in view["months"].items():
            for month in months:
                if month["status"] == "unverified":
                    result[key]["unknown"].append(f"{year}-{month['month']:02}")
                result[key]["expected"] += month["expected"] or 0
                result[key]["registered"] += month["received"] or 0
                result[key]["absent"].extend(month["missing_dates"])
    return result


def stock_check(settings, day, domain, item, cached=None):
    ref = item["data"] if domain == "daily" else item["ref"]
    reader = PublicationReader(settings)
    if cached and cached.get("ref") == ref and cached["ok"]:
        reader.file(ref)
        return cached
    a = audit_stock_day(settings, domain, day)
    ok = a["status"] == "complete" and bool(a["expected"])
    problems = []
    if not ok:
        problems.append(note(day, domain, a.get("note") or "证券名单或字段待核", CONFLICT,
                             a.get("pending") or 1, [x["stock_code"] for x in a.get("details", [])
                                                   if x["status"] != HALT]))
    if a.get("suspended"):
        problems.append(note(day, domain, "按停牌证据核对", HALT, a["suspended"]))
    if domain == "daily":
        f = a.get("finance", {})
        if f.get("status") != "complete" or f.get("checked") != a["expected"]:
            ok = False
            problems.append(note(day, "finance", f.get("reason") or "财报或市值待核", RETRY,
                                 f.get("pending") or 1, f.get("examples", [])))
        else:
            for key in ("ep", "bp", "market_cap_cny"):
                missing = item["summary"]["missing_counts"][key]
                if missing:
                    problems.append(note(day, "finance", key.upper(), EXPLAINED, missing))
    else:
        for channel, reason in reader.json(ref).get("channel_failures", {}).items():
            if not ok:
                problems.append(note(day, domain, channel + " / " + reason))
    out = dict(ref=ref, ok=ok, expected=a["expected"], suspended=a.get("suspended"), issues=problems)
    if domain == "opening_auction":
        out.update(traded=item["traded"], no_trade=item["no_trade"], pending=a["pending"])
    return out


def minute_needs_retry(part):
    if not part:
        return True
    return any(x["coverage"].get("request_failed") or x["coverage"].get("daily_comparison_failed")
               for x in part["statistics"].values())


def minute_check(settings, day, part, expected, cached=None):
    if cached and cached.get("ref") == part["ref"] and cached.get("expected") == expected:
        PublicationReader(settings).file(part["ref"])
        return cached
    from .minute_source import build_plan, day_reference
    roster = day_reference(settings, day, build_plan(settings, day, day)["days"][day])
    verdict = minute_acceptance.inspect_publication(settings, day, roster, part)
    problems = []
    if len(roster) != expected or verdict.get("issues"):
        problems.append(note(day, "minute_bars", "名单或分钟分区凭据不一致", CONFLICT))
    for adjustment, summary in verdict["adjustments"].items():
        if summary["suspended"]:
            problems.append(note(day, adjustment, "停牌无成交", HALT, summary["suspended"]))
        for key, count in summary["issues"].items():
            if key == "unresolved_stock_rows" and len(summary["issues"]) > 1:
                continue
            category = (RETRY if key in ("request_failed", "daily_comparison_failed")
                        else CONFLICT if "difference" in key or "mismatch" in key else PROVIDER)
            problems.append(note(day, adjustment, key, category, count, summary["stock_examples"]))
    return dict(ref=part["ref"], ok=verdict["complete"] and len(roster) == expected, expected=expected,
                issues=problems)


def history_exceptions(settings, through):
    from . import lhb_catalog
    totals = Counter()
    legacy = minute_catalog.partitions(settings, "2013-01-01", min(through, "2026-11-27"))
    for part in legacy:
        for adjustment, item in part["statistics"].items():
            for reason, count in item["coverage"].items():
                if reason not in SUSPENDED and reason != "accepted":
                    totals[adjustment + "/" + reason] += count
    stats = lhb_catalog.status(settings, billing=False)
    return dict(minute_legacy=dict(totals),
                lhb={k: stats.get(k) for k in ("sessions", "empty_unverified", "placeholders", "unmatched", "ambiguous")},
                auction_sessions=len(opening_auction.releases(settings)))


def index_check(settings, day):
    rows = data_api.read_ths_index_ranking(settings, day, "combined")
    checks = data_api.ths_index_member_coverage(settings, day)
    issues = []
    if not rows or any(r["directory_date"] != day for r in rows):
        issues.append(note(day, "directory", "缺当日目录"))
    for key, target in (("all_fields", True), ("status", "verified")):
        codes = [r["index_code"] for r in rows if r.get(key) != target]
        if codes:
            issues.append(note(day, "indices" if key == "all_fields" else "breadth",
                               "日行情或涨跌家数不全", PROVIDER, len(codes), codes))
    for key in MEMBERS:
        item = checks[key]
        if not item["all_16_registered"] or item["observed"] != item["expected"]:
            issues.append(note(day, key, "成分名单待核", PROVIDER, max(1, item["expected"] - item["observed"])))
    return dict(ok=not issues, issues=issues, codes=len(rows), **{k: checks[k]["observed"] for k in MEMBERS})
