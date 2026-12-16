"""仅为衔接审计统计报价标签。收益数据不进入估值面板。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from . import data_api
from .closing_monthly import HORIZONS
from .market_factor_diagnostics import label_sources

KEY = ["trade_date", "stock_code", "security_id"]


def _align(frame, keys):
    index = pd.MultiIndex.from_frame(keys[KEY])
    values = frame.set_index(KEY, verify_integrity=True)
    if len(index) != len(values) or not index.isin(values.index).all():
        raise ValueError("标签与行情证券日不一致")
    return values.reindex(index).reset_index()


def _labels(keys, sessions, frame=None, *, legacy=False):
    """按已收盘的交易所日历计到期数。未发布、到期无报价和尚未到期分别计数。"""
    calendar = pd.DatetimeIndex(sessions)
    if not calendar.is_monotonic_increasing or not calendar.is_unique:
        raise ValueError("标签日历无效")
    offset = calendar.get_indexer(keys.trade_date)
    if (offset < 0).any():
        raise ValueError("信号日超出交易日历")
    result = {}
    if frame is not None:
        frame = _align(frame, keys)
        entry = frame["label_open_post_entry_date" if legacy else "entry_date"]
    for horizon in HORIZONS:
        pos = offset + 1 + horizon
        due = pos < len(calendar)
        valid = np.zeros(len(keys), dtype=bool)
        detail = {}
        if frame is not None:
            if legacy:
                exit_day = frame[f"label_open_post_exit_date_{horizon}"]
                quoted = frame[f"label_open_post_{horizon}"]
                flag = frame[f"label_open_post_valid_{horizon}"]
                if not flag.eq(quoted.notna()).fillna(False).all():
                    raise ValueError("旧版标签有效标志与数值不符")
                available = frame[f"label_open_post_available_at_{horizon}"]
                expected = exit_day.dt.tz_localize("Asia/Shanghai") + pd.Timedelta(hours=15, minutes=1)
                if not available.eq(expected).fillna(False).all():
                    raise ValueError("旧版收益可用时钟不符")
                detail = frame.loc[due & ~flag, f"label_open_post_status_{horizon}"].value_counts().to_dict()
            else:
                exit_day = frame[f"exit_date_{horizon}d"]
                quoted = frame[f"return_{horizon}d"]
            if (quoted.notna() & (exit_day.isna() | entry.isna() | ~np.isfinite(quoted))).any():
                raise ValueError("报价缺少入场或退出日，或取值非法")
            for actual, step in ((entry, offset + 1), (exit_day, pos)):
                expected_day = calendar.take(np.where(step < len(calendar), step, -1), fill_value=pd.NaT)
                observed = actual.notna() & ((step < len(calendar)) | actual.le(calendar[-1]))
                if (observed & ~actual.eq(expected_day)).any():
                    raise ValueError("收益日期偏离交易所 T+1 至 T+1+h")
            valid = due & quoted.notna().to_numpy()
        unpublished = due if frame is None else np.zeros(len(keys), dtype=bool)
        result[str(horizon)] = dict(
            rows=len(keys),
            valid=int(valid.sum()),
            awaiting=int((~due).sum()),
            matured_unpublished=int(unpublished.sum()),
            matured_unavailable=int((due & ~valid & ~unpublished).sum()),
            legacy_reasons=detail,
        )
    return result


def audit_labels(settings, reader, snapshot, daily, market, close, anchor):
    """核对旧 Core 与新月表的输入指针。仅统计截止收盘日已成熟的标签。"""
    days = sorted(daily.trade_date.unique())
    month = market["months"][anchor]
    pin = label_sources(reader, [anchor], market["sources"]).get(anchor)
    if not pin or any(pin[k] != month["source"][k] for k in ("open_selection", "base_core")):
        raise ValueError("旧版收益与行情 Core 不一致")
    archive = snapshot["datasets"]["daily"]["monthly"]
    output = {}
    for period, keys in daily.groupby(daily.trade_date.dt.strftime("%Y-%m")):
        if period == anchor:
            frame = data_api.read_pinned_parquet(reader.file(pin["data"]))
            digest = pin["data"]["sha256"]
        elif period in archive:
            item = archive[period]
            inputs = item["inputs"]
            refs = inputs["days"]
            if (
                inputs["identity"] != month["inputs"]
                or any(close["days"].get(d, {}).get("data") != ref for d, ref in refs.items())
                or not set(keys.trade_date.dt.strftime("%Y-%m-%d")).issubset(refs)
                or not refs
                or max(refs) != item["through"]
                or item["price_mismatches"] != 0
            ):
                raise ValueError("月度收益与盘后日线或身份依据不一致")
            frame = data_api.read_closing_month(settings, month=period, snapshot=snapshot)
            if len(frame) != item["rows"] or not frame.trade_date.dt.strftime("%Y-%m").eq(period).all():
                raise ValueError("月度收益行数或月份不符")
            for horizon in HORIZONS:
                end = frame[f"exit_date_{horizon}d"]
                quoted = frame[f"return_{horizon}d"]
                recorded = item["labels"][str(horizon)]
                if (
                    end.gt(item["through"]).any()
                    or recorded["valid"] != quoted.notna().sum()
                    or recorded["awaiting"] != end.isna().sum()
                    or recorded["unavailable"] != (end.notna() & quoted.isna()).sum()
                ):
                    raise ValueError("月度收益与发布摘要不一致")
            frame = frame.loc[frame.trade_date.le(days[-1])]
            digest = item["data"]["sha256"]
        else:
            frame = digest = None
        output[period] = dict(sha256=digest, horizons=_labels(keys, days, frame, legacy=period == anchor))
    return output
