"""Core 结构与金融语义分开验收；小样本通过不等于研究可用。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from .normalize import KEYS, SCHEMAS


REQUIRED_VALUES = {
    "daily_prices": ("stock_code", "trade_date", "open", "high", "low", "close",
                     "volume_native", "amount_native", "trade_status_native"),
    "security_observations": ("stock_code", "provider_name", "provider_status", "historical_fields_verified"),
    "status_events": ("event_id", "stock_code", "announcement_date", "effective_date", "event_type_native", "available_at"),
    "calendar": ("exchange", "calendar_date", "is_trading_day"),
    "universe": ("stock_code", "trade_date", "bar_present", "keep_existing_position"),
}


def validate_core(tables: dict[str, pd.DataFrame]) -> dict:
    """返回仅计数的可序列化报告，不把供应商行情或认证数据写入报告。"""
    findings, duplicates, profiles, counts = [], [], {}, {}

    def fail(table, check, count):
        if count:
            findings.append({"table": table, "check": check, "count": int(count), "severity": "FAIL"})

    for name, frame in tables.items():
        counts[name] = len(frame)
        if name not in SCHEMAS:
            fail(name, "unknown_table", 1)
            continue
        missing = set(SCHEMAS[name]).difference(frame.columns)
        fail(name, "missing_columns", len(missing))
        if missing:
            continue
        required = set(REQUIRED_VALUES[name]) | {"source", "raw_batch_id", "observed_at"} | set(KEYS[name])
        for col in sorted(required):
            fail(name, "null:" + col, frame[col].isna().sum())
        # 同键同值可去重；不同来源批次元数据不属于金融业务冲突。
        business = [col for col in frame if col not in {"raw_batch_id", "observed_at"}]
        effective = frame[business + [c for c in KEYS[name] if c not in business]].drop_duplicates()
        conflict_rows = effective.duplicated(list(KEYS[name]), keep=False)
        fail(name, "conflicting_business_keys", conflict_rows.sum())
        duplicates.append({"table": name, "identical_rows": int(len(frame) - len(effective))})
        if "stock_code" in frame:
            invalid = ~frame.stock_code.astype("string").str.fullmatch(r"\d{6}\.(?:SH|SZ|BJ)").fillna(False)
            fail(name, "invalid_stock_code", invalid.sum())
        for col, kind in SCHEMAS[name].items():
            if kind in {"DATE", "TIMESTAMPTZ"}:
                parsed = pd.to_datetime(frame[col], errors="coerce", utc=(kind == "TIMESTAMPTZ"))
                fail(name, "invalid_date:" + col, (frame[col].notna() & parsed.isna()).sum())
                if kind == "DATE":
                    fail(name, "non_midnight_business_date:" + col, (parsed.notna() & parsed.ne(parsed.dt.normalize())).sum())
            if kind == "DOUBLE":
                numeric = pd.to_numeric(frame[col], errors="coerce")
                values = numeric.to_numpy(dtype=float, na_value=np.nan)
                fail(name, "nonfinite:" + col, (~np.isfinite(values) & frame[col].notna().to_numpy()).sum())
            if kind == "BOOLEAN":
                invalid_bool = frame[col].map(lambda value: not isinstance(value, (bool, np.bool_)) if pd.notna(value) else False)
                fail(name, "invalid_boolean:" + col, invalid_bool.sum())
        fail(name, "unexpected_source", frame.source.ne("pandadata").fillna(True).sum())
        if name == "daily_prices":
            prices = frame[["open", "high", "low", "close"]].apply(pd.to_numeric, errors="coerce")
            finite = pd.Series(np.isfinite(prices.to_numpy(dtype=float, na_value=np.nan)).all(axis=1), index=frame.index)
            bad = ((prices.high < prices[["open", "close", "low"]].max(axis=1)) |
                   (prices.low > prices[["open", "close", "high"]].min(axis=1)) |
                   (prices <= 0).any(axis=1)) & finite
            fail(name, "invalid_ohlc", bad.sum())
            for col in ("volume_native", "amount_native"):
                fail(name, "negative:" + col, pd.to_numeric(frame[col], errors="coerce").lt(0).sum())
            profiles["trade_status_native"] = {
                str(key): int(value) for key, value in frame.trade_status_native.fillna("<null>").value_counts().items()
            }
        elif name == "security_observations":
            listed = pd.to_datetime(frame.listed_date, errors="coerce")
            delisted = pd.to_datetime(frame.delisted_date, errors="coerce")
            fail(name, "delisted_before_listing", (delisted.notna() & listed.notna() & delisted.lt(listed)).sum())
        elif name == "status_events":
            announced = pd.to_datetime(frame.announcement_date, errors="coerce")
            available = pd.to_datetime(frame.available_at, errors="coerce")
            fail(name, "event_available_before_next_day", (available < announced + pd.Timedelta(days=1)).sum())
        elif name == "calendar":
            fail(name, "invalid_exchange", (~frame.exchange.astype("string").isin(["SH", "SZ", "BJ", "HK", "US"])).sum())
        elif name == "universe":
            fail(name, "position_disappears", frame.keep_existing_position.ne(True).fillna(True).sum())
            fail(name, "suspended_new_entry", (frame.is_suspended.eq(True).fillna(False) &
                                               ~frame.tradable_for_new_entry.eq(False).fillna(False)).sum())
    unknowns = [
        "价格复权方式、成交量及成交额单位尚未完成覆盖范围验证。",
        "供应商日线状态枚举尚未建立可推广的停复牌事实映射；缺行不能认定为停牌。",
        "证券观察快照的历史字段尚未验证；名称和当前名单不能还原历史股票池。",
        "ST撤销与叠加事件未映射完整状态机；公告次日可得不代表事件覆盖完整。",
        "日历仅代表实际请求的exchange，不能外推沪深北全部年份。",
        "候选网格仅覆盖已观察代码和日期，未验证全市场、退市覆盖及成交约束。",
    ]
    return {"structural_pass": not findings, "research_ready": False,
            "overall": "FAIL" if findings else "UNVERIFIED", "structural_findings": findings,
            "financial_unknowns": unknowns, "deduplication": duplicates, "profiles": profiles,
            "row_counts": counts}
