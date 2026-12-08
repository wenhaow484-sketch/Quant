"""Full-history profiles for the selected data domain in the local workbench."""
from __future__ import annotations

from functools import lru_cache
import json
from datetime import date

import duckdb

from . import closing_update, early_financial_live, financial_canonical, lhb_catalog, market_factor_store, minute_catalog, opening_auction
from .config import PROJECT_ROOT, Settings
from .data_api import READ_DUCKDB_CONFIG, read_pinned_parquet
from .market_factor_sources import selected_views
from .published_experiments import PublicationReader
from .workbench_auction_acceptance import auction_accepted_quality

_SOURCE_ERRORS = (OSError, ValueError, TypeError, KeyError, duckdb.Error)


def _fact(label, value, unit=""):
    return {"label": label, "value": (f"{value:,}" if isinstance(value, int) else str(value)) + unit}


def _card(scope, facts, note, source):
    return dict(scope=scope, facts=facts, note=note, source=source)


def _span(values):
    return f"{min(values)} 至 {max(values)}"


@lru_cache(maxsize=256)
def _archive_days(settings, month, root, manifest_path, manifest_hash):
    # The cache is tied to this immutable Core partition. A new incremental day
    # never requires rescanning unchanged historical price files.
    reader = PublicationReader(settings)
    base = dict(root=root, manifest=dict(path=manifest_path, sha256=manifest_hash))
    with duckdb.connect(config=READ_DUCKDB_CONFIG) as connection:
        selected_views(reader, connection, base, ("daily_prices",))
        rows = connection.execute(
            "SELECT DISTINCT trade_date::DATE FROM daily_prices WHERE close IS NOT NULL"
        ).fetchall()
    dates = frozenset(str(day) for (day,) in rows)
    if any(not d.startswith(month + "-") for d in dates):
        raise ValueError("历史日线超出所属月份")
    return dates


def _increment_days(settings, release):
    received = set()
    reader = PublicationReader(settings)
    for day, entry in release.get("days", {}).items():
        summary = entry.get("summary", {})
        missing = summary.get("missing_counts", {}).get("close")
        if missing is None or summary.get("securities") is None:
            frame = read_pinned_parquet(reader.file(entry["data"]), columns=("trade_date", "close"))
            if not frame.trade_date.astype(str).str[:10].eq(day).all():
                raise ValueError("增量日线超出所属交易日")
            has_close = frame.close.notna().any()
        else:
            if summary.get("trade_date") != day or not 0 <= missing <= summary["securities"]:
                raise ValueError("增量日线汇总与证券数不符")
            has_close = summary["securities"] > missing
        if has_close:
            received.add(day)
    return received


def _daily(settings):
    _, history = market_factor_store.current_market(settings)
    closing = closing_update.latest(settings)
    archived = (history or {}).get("months", {})
    incremental = _increment_days(settings, closing or {})
    dates = incremental.copy()
    for month, metadata in archived.items():
        core = metadata["source"]["base_core"]
        ref = core["manifest"]
        dates.update(_archive_days(settings, month, core["root"], ref["path"], ref["sha256"]))
    if not dates:
        raise ValueError("无已发布日线")
    facts = [_fact("已登记交易日", len(dates), " 天"), _fact("历史归档", len(archived), " 个月"),
             _fact("已并入的增量日线", len(incremental), " 天")]
    note = "历史与增量按日期去重。当天至少有一个有效收盘价才登记，单股完整性在日期明细核验。"
    if not history or not closing:
        note += " 当前仅统计已取得的发布，另一来源尚未登记。"
    return _card(_span(dates), facts, note, "历史行情分区与收盘日线发布")


def _auction(settings):
    dates = opening_auction.releases(settings)
    if not dates:
        raise ValueError("无竞价分区")
    facts = [_fact("已登记交易日", len(dates), " 天")]
    note = "逐股验收报告尚未发布。"
    try:
        audit = auction_accepted_quality(settings)
    except _SOURCE_ERRORS:
        audit = None
        note = "当前可核对登记交易日，逐股验收报告待核。"
    if audit:
        facts.extend([_fact("验收版核准证券日", audit["usable"], " 个"),
                      _fact("验收版确认全天停牌", audit["suspended"], " 个证券日")])
        note = (f"逐股验收覆盖 {audit['first']} 至 {audit['last']}，待核 {audit['pending']:,} 个证券日。"
                "核准数含有成交和已确认零成交。")
    return _card(_span(dates), facts, note, "开盘竞价发布目录与冻结逐股验收报告")


def _minute(settings):
    parts = minute_catalog.partitions(settings, "0001-01-01", "9999-12-31")
    if not parts:
        raise ValueError("无分钟分区")
    dates = {p["day"] for p in parts}
    if len(parts) != len(dates):
        raise ValueError("分钟分区日期重复")
    facts = [_fact("已发布交易日", len(dates), " 天")]
    rows = [p["statistics"].get("plain", {}).get("rows") for p in parts]
    note = "根数按逐日正式分区的普通分钟线累加，后复权记录另存。"
    if all(isinstance(n, int) and n >= 0 for n in rows):
        facts.append(_fact("普通分钟线", sum(rows), " 根"))
    else:
        note = "部分历史分区缺少普通分钟根数汇总。"
    return _card(_span(dates), facts, note, "1 分钟行情发布目录与分区统计")


def _lhb(settings):
    if not lhb_catalog.db_path(settings).is_file():
        raise ValueError("无龙虎榜目录")
    report = lhb_catalog.status(settings, billing=False)
    if not report["sessions"]:
        raise ValueError("无龙虎榜交易日")
    facts = [_fact("已登记交易日", report["sessions"], " 天"), _fact("上榜事件记录", report["events"], " 条")]
    placeholders = report.get("placeholders")
    note = "仅上榜证券有事件记录。"
    if placeholders is not None and report["seats"] is not None:
        if not 0 <= placeholders <= report["seats"]:
            raise ValueError("龙虎榜席位数与空占位不符")
        facts.append(_fact("有内容的席位明细", report["seats"] - placeholders, " 条"))
        note += f"席位明细已剔除 {placeholders:,} 条空占位。"
    return _card(_span((report["first"], report["last"])), facts, note, "龙虎榜事件、席位及逐日覆盖目录")


def _signal_months(index):
    if not isinstance(index, dict) or not index:
        raise ValueError("财务特征月份待核")
    for month in index:
        if date.fromisoformat(month + "-01").isoformat()[:7] != month:
            raise ValueError("财务月份不规范")
    return index


def _feature_release(settings, reader, config):
    # The quality page selects published recovery / V9 / V8, in this order.
    # The data facade may additionally serve immutable materialized recovery months.
    target_file = config / "target_recovery_release_v1.json"
    target = None
    if target_file.is_file():
        target = json.loads(target_file.read_bytes())
        if not isinstance(target, dict) or not isinstance(target.get("published"), bool):
            raise ValueError("财务补缺发布状态待核")
    if target is None or target["published"]:
        canonical = financial_canonical.latest_release(settings)
        if target or canonical:
            upstream = target["panel"] if target else canonical["upstream_release"]
            panel = reader.json(upstream)
            months = _signal_months(reader.json(panel["outputs"]["months"]))
            note = ""
            if canonical:
                materialized = _signal_months(canonical["months"])
                if canonical["upstream_release"] != upstream or any(
                    month not in months or record["upstream_target_recovery"] != months[month]
                    for month, record in materialized.items()
                ):
                    raise ValueError("财务物化发布与上游月份不一致")
                note = f"其中 {len(materialized):,} 个信号月已单层物化。"
                if not target:
                    return materialized, financial_canonical.KIND, note
            return months, target["version"], note

    for filename, requires_published in (("ml_complete_release_v9.json", True), ("ml_disclosure_release_v8.json", False)):
        pin_file = config / filename
        if not pin_file.is_file():
            continue
        pin = json.loads(pin_file.read_bytes())
        # V8 predates the flag and identifies the publication by its pinned panel.
        if not isinstance(pin, dict):
            raise ValueError("财务发布格式待核")
        published = pin.get("published", not requires_published)
        if not isinstance(published, bool):
            raise ValueError("财务发布状态待核")
        if published:
            return _signal_months(reader.json(pin["panel"])["months"]), pin["version"], ""
    raise ValueError("无已发布的财务面板")


def _finance(settings):
    reader = PublicationReader(settings)
    config = PROJECT_ROOT / "config"
    months, version, detail = _feature_release(settings, reader, config)
    facts = [_fact("财务特征信号月", len(months), " 个月"), _fact("特征发布版本", version)]
    note = "信号月份、财报所属报告期和首次披露日分别记录。" + detail
    early_pin = config / "early_financial_release_v2.json"
    if early_pin.is_file():
        try:
            early, _, _ = early_financial_live.current(reader, json.loads(early_pin.read_bytes()))
            if early.get("months"):
                facts.insert(1, _fact("早期财务输入", len(early["months"]), " 个月"))
                note += f"另有早期输入，覆盖 {_span(early['months'])}。"
        except _SOURCE_ERRORS:
            note += "早期财务输入发布待核。"
    return _card(_span(months) + "（特征信号月）", facts, note, "财务特征与早期财务输入的独立正式发布清单")


def dataset_overview(settings: Settings, domain: str) -> dict:
    """Return scope, facts, note and source for one selected domain, without writes."""
    profiles = {"daily": _daily, "opening_auction": _auction, "minute_bars": _minute,
                "lhb": _lhb, "finance": _finance}
    if domain not in profiles:
        raise ValueError("未知数据类型")
    try:
        return profiles[domain](settings)
    except _SOURCE_ERRORS:
        return _card("覆盖待核", [], "当前发布或所需的核验依据尚不可用。", "尚未核实")
