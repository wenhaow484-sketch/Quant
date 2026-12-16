"""统一市场数据查询边界。证券筛选永不改变分区覆盖的分母。"""

from datetime import date
from typing import Any

import pandas as pd


def date_range(first: str, last: str) -> tuple[str, str]:
    start, end = date.fromisoformat(first).isoformat(), date.fromisoformat(last).isoformat()
    if start > end:
        raise ValueError("day_from 不能晚于 day_to")
    return start, end


def security_code(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("证券代码不能为空")
    return value.strip().upper()


def securities(values):
    if values is None:
        return None
    if isinstance(values, str):
        raise ValueError("symbols 需要证券代码列表")
    values = list(values)
    if any(code is None for code in values):
        raise ValueError("symbols 需要证券代码列表")
    return {security_code(code) for code in values}


def check_limit(limit: int | None, maximum: int | None = None) -> None:
    if limit is not None and (type(limit) is not int or limit < 1 or (maximum and limit > maximum)):
        raise ValueError("limit 须为正整数" + (f"且不超过 {maximum}" if maximum else ""))


def coverage(start, end, days, *, expected=None, strict=False) -> dict[str, Any]:
    """无交易日历时只声明实际看到了哪些分区，不猜测周末、休市或缺失。"""
    observed = sorted(set(days))
    planned = None if expected is None else set(expected)
    missing = None if planned is None else sorted(planned.difference(observed))
    unexpected = None if planned is None else sorted(set(observed) - planned)
    if strict and (missing or planned is None):
        raise ValueError(f"交易日分区未确认完整，缺失 {missing if missing is not None else '日历依据'}")
    if strict and unexpected:
        raise ValueError(f"交易日历外的分区 {unexpected}")
    return dict(
        requested_range=(start, end),
        range=(observed[0], observed[-1]) if observed else None,
        published_days=observed,
        missing_days=missing,
        unexpected_days=unexpected,
        coverage_status="partial"
        if missing or unexpected
        else "complete"
        if expected is not None
        else "observed_only"
        if observed
        else "no_publication",
    )


def describe(frame: pd.DataFrame, *, dataset: str, total: int | None = None, **meta) -> pd.DataFrame:
    count = len(frame) if total is None else total
    frame.attrs.update(
        dataset=dataset, total_rows=count, returned_rows=len(frame), truncated=len(frame) < count, **meta
    )
    return frame


def expected_days(settings, start, end, snapshot=None):
    """Strict requests require a complete, independent trading calendar."""
    if snapshot is not None:
        from .snapshots import resolve_domain, _calendar

        calendar = _calendar(settings, resolve_domain(snapshot, "daily"))
        if not calendar or start < calendar[0] or end > calendar[-1]:
            raise ValueError("请求超出已冻结日历的覆盖范围")
        return [d for d in calendar if start <= d <= end]
    from .calendar import exchange_sessions

    return exchange_sessions(settings, start, end)
