"""只读采集监控。登记、任务回执和上次巡检使用各自的时间与分母。"""

from collections import Counter
from datetime import datetime, timedelta
import json
from math import ceil

from .. import closing_monthly, closing_update, data_api, minute_catalog, minute_job, opening_auction
from .. import (
    collection_evidence,
    financial_continuation,
    minute_history_evidence,
    minute_history_review,
    minute_history_supplement,
    premarket_review,
    premarket_signal_quality,
    quality_reviews,
)
from .. import ths_history
from ..datasets.lhb import manifest_refs, monthly
from ..minute_evidence import billing_today
from ..minute_quality import SUSPENDED
from ..request_control import BILLING_TIMEZONE
from ..workbench_api import DuckDBError

READ_ERRORS = (OSError, ValueError, KeyError, TypeError, DuckDBError)
ACTIVE = {"started", "fetching", "validating", "day_indexed"}
BATCH_SIZE = 512
HISTORY_SUPPORT = "ef508a54210fde4b249b4609759352e8c7ac8a869d62a6c09d893c30e9ea181d"
HISTORY_SUPPLEMENT = "647a086ab9f681b357202e5069da4cc3da529ebef54bafdfdd39f43c5d9a9691"


def local_time(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(BILLING_TIMEZONE) if stamp.tzinfo else None
    except ValueError:
        return None


def _state(folder, now):
    saved = json.loads((folder / "run.json").read_bytes())
    if not isinstance(saved, dict) or not isinstance(saved.get("phase"), str):
        raise ValueError("invalid_minute_state")
    updated = local_time(saved.get("updated_at"))
    check = local_time(saved.get("next_check_at") or saved.get("resume_at"))
    pending = saved.get("pending") or []
    if not isinstance(pending, list) or not all(isinstance(p, str) for p in pending):
        raise ValueError("invalid_minute_pending")
    phase = saved["phase"]
    fresh = updated is not None and timedelta() <= now - updated < timedelta(minutes=30)
    return dict(
        phase=phase,
        updated=updated,
        check=check,
        pending=pending,
        stale=phase in ACTIVE and not fresh,
        overdue=check is not None and check <= now,
        **{
            k: saved.get(k)
            for k in ("day", "next_day", "category", "quota_module", "method", "group", "groups")
        },
    )


def _transfer(folder, now):
    path = folder / "transfer_admission.json"
    if not path.is_file():
        return {}
    record = json.loads(path.read_bytes())
    if not isinstance(record, dict) or type(record.get("ready")) is not bool:
        raise ValueError("invalid_transfer_record")
    checked = local_time(record.get("checked_at"))
    until = local_time(record.get("until"))
    valid = checked is not None and until is not None and checked <= now < until
    pending = record.get("pending") or []
    if not isinstance(pending, list) or not all(isinstance(p, str) for p in pending):
        raise ValueError("invalid_transfer_pending")
    return dict(
        day=record["day"],
        checked=checked,
        until=until,
        isolated=record.get("isolated"),
        ready=record["ready"] if valid else None,
        pending=pending,
    )


def _last_lhb_day(settings):
    refs = manifest_refs(settings)
    if not refs:
        return None
    month = max(refs)
    return max(monthly(settings, {month: refs[month]})[month]["days"])


def _plan_days(settings, folder):
    # 只核验已有的冻结计划。不能调用会在缺失时生成计划的 frozen_plan。
    ref, plan = minute_job._read_plan(settings, folder, minute_job.START, minute_job.END, BATCH_SIZE)
    days = set(plan["days"])
    if not days or min(days) < minute_job.START or max(days) > minute_job.END:
        raise ValueError("invalid_history_dates")
    return days, ref["sha256"]


def _minute_parts(settings, now):
    # partitions 在目录文件缺失时会返回空列表，此时不能断言登记为零。
    if not minute_catalog.location(settings).is_file():
        raise FileNotFoundError("minute_catalog")
    return minute_catalog.partitions(settings, minute_job.START, now.date().isoformat())


def _indexed_events(folder, indexed, now):
    # 相同交易日的重发不重复计速。已被替换的版本不作为当前登记的证据。
    first: dict[str, datetime] = {}
    witnessed = set()
    latest = None
    with (folder / "events.jsonl").open("rb") as handle:
        for line in handle:
            if not line.endswith(b"\n"):
                break  # 正在追加的最后一行
            event = json.loads(line)
            if event["phase"] != "day_indexed":
                continue
            day = event["day"]
            stamp = local_time(event.get("updated_at"))
            if day not in indexed or stamp is None or stamp > now:
                continue
            first[day] = min(first.get(day, stamp), stamp)
            if event.get("manifest") == indexed[day]["ref"]:
                witnessed.add(day)
                if not latest or stamp > latest[0]:
                    latest = (stamp, day)
    recent = sum(first[day] >= now - timedelta(days=7) for day in witnessed)
    return dict(last=latest, recent=recent)


def _quality(parts):
    rows = {}
    for key in minute_job.METHODS:
        counts: Counter[str] = Counter()
        expected = 0
        for part in parts:
            stats = part["statistics"][key]
            counts.update(stats["coverage"])
            expected += stats["expected"]
        if counts.total() != expected:
            raise ValueError("minute_coverage_denominator")
        passed = counts.pop("accepted", 0)
        suspended = sum(counts.pop(name, 0) for name in SUSPENDED)
        rows[key] = dict(
            expected=expected,
            passed=passed,
            suspended=suspended,
            isolated=counts.total(),
            reasons=counts.most_common(),
        )
    return rows


def _estimate(history, state, now):
    # 只对活跃且有近期登记的任务估计“补齐日期”，速度含等待时间，不推算质量修复或最终验收。
    last, recent = history.get("last"), history.get("recent")
    if (
        not history.get("missing")
        or state.get("phase") not in ACTIVE
        or state.get("stale")
        or not last
        or now - last[0] > timedelta(hours=24)
        or not recent
    ):
        return None
    return now.date() + timedelta(days=ceil(history["missing"] * 7 / recent))


def _history_supplement(settings, support):
    if not support:
        return None
    result = minute_history_supplement.status(settings, HISTORY_SUPPLEMENT)
    if result and (
        result["parent"] != support["receipt"]
        or result["summary"]["decisions"]["matched"] != support["matched"]
        or result["historical_only"] is not True
        or result["research_ready"] is not False
        or result["executable"] is not False
        or result["replaces_minutes"] is not False
    ):
        raise ValueError("history_supplement_scope")
    return result


def collection_status(settings, *, now=None):
    """仅在用户展开监控时读取。各来源独立失败，缺证时不回退到旧报告。"""
    now = (now or datetime.now(BILLING_TIMEZONE)).astimezone(BILLING_TIMEZONE)
    errors = []

    def read(label, fn):
        try:
            return fn()
        except READ_ERRORS as exc:
            errors.append(f"{label}（{type(exc).__name__}）")
            return None

    folder = minute_job.job_folder(settings, minute_job.START, minute_job.END, BATCH_SIZE)
    state = read("任务状态", lambda: _state(folder, now)) or {}
    plan = read("冻结计划", lambda: _plan_days(settings, folder))
    parts = read("分钟登记", lambda: _minute_parts(settings, now))
    history: dict = {}
    quality: dict = {}
    if parts is not None and plan:
        days, digest = plan
        if state.get("next_day") and state["next_day"] not in days:
            state["next_day"] = None
            errors.append("任务断点不在冻结计划内")
        indexed = {row["day"]: row for row in parts if row["day"] in days}
        absent = days.difference(indexed)
        history = dict(
            expected=len(days),
            registered=len(indexed),
            missing=len(absent),
            next_gap=max(absent, default=None),
            first=min(days),
            end=max(days),
            plan=digest,
        )
        events = read("登记回执", lambda: _indexed_events(folder, indexed, now))
        history.update(events or {})
        history["eta"] = _estimate(history, state, now)
        if indexed:
            quality = read("分钟质量", lambda: _quality(indexed.values())) or {}
    dates = {
        "daily": read(
            "日线", lambda: max((closing_update.latest(settings) or {}).get("days", {}), default=None)
        ),
        "opening_auction": read("竞价", lambda: max(opening_auction.releases(settings), default=None)),
        "minute_bars": max((row["day"] for row in (parts or [])), default=None),
        "lhb": read("龙虎榜", lambda: _last_lhb_day(settings)),
    }
    indices = read("指数", lambda: data_api.ths_index_status(settings)["domains"]) or {}
    dates.update({k: row.get("last_date") for k, row in indices.items()})
    support = read("新增分钟跨源证据", lambda: minute_history_evidence.status(settings, HISTORY_SUPPORT))
    return dict(
        now=now,
        dates=dates,
        history=history,
        state=state,
        quality=quality,
        signal_quality=read("候选重叠复核", lambda: premarket_signal_quality.status(settings)),
        history_review=read("新增历史分钟", lambda: minute_history_review.status(settings)),
        history_support=support,
        history_supplement=read("新增普通分钟观察", lambda: _history_supplement(settings, support)),
        evidence=read("复核版本", lambda: collection_evidence.status(settings)),
        financial=read("财务衔接", lambda: financial_continuation.status(settings)),
        premarket=read("盘前检查", lambda: premarket_review.status(settings)),
        ths_receipt=read("板块补库", lambda: ths_history.latest(settings)),
        valuation=read("估值复核", lambda: quality_reviews.status(settings, "valuation")),
        lhb=read("龙虎榜复核", lambda: quality_reviews.status(settings, "lhb")),
        transfer=read("传输许可", lambda: _transfer(folder, now)) or {},
        months=read("月度标签", lambda: closing_monthly.latest(settings)) or {},
        billing=read("额度", lambda: billing_today(settings, now.date().isoformat())) or {},
        errors=errors,
    )
