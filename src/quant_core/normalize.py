"""PandaData 响应到 Core 的保守映射；不推断未知单位或历史状态。"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime

import pandas as pd


LINEAGE = {"source": "VARCHAR", "raw_batch_id": "VARCHAR", "observed_at": "TIMESTAMPTZ"}
SCHEMAS = {
    "daily_prices": {
        "stock_code": "VARCHAR", "trade_date": "DATE", "open": "DOUBLE", "high": "DOUBLE",
        "low": "DOUBLE", "close": "DOUBLE", "volume_native": "DOUBLE", "amount_native": "DOUBLE",
        "trade_status_native": "VARCHAR", "price_adjustment": "VARCHAR", "volume_unit": "VARCHAR",
        "amount_unit": "VARCHAR", "is_suspended": "BOOLEAN", **LINEAGE,
    },
    "security_observations": {
        "stock_code": "VARCHAR", "provider_name": "VARCHAR", "listed_date": "DATE",
        "delisted_date": "DATE", "provider_status": "VARCHAR", "requested_asof_date": "DATE",
        "historical_fields_verified": "BOOLEAN", **LINEAGE,
    },
    "status_events": {
        "event_id": "VARCHAR", "stock_code": "VARCHAR", "announcement_date": "DATE",
        "effective_date": "DATE", "event_type_native": "VARCHAR", "event_name_native": "VARCHAR",
        "event_description_native": "VARCHAR", "available_at": "DATE", **LINEAGE,
    },
    "calendar": {
        "exchange": "VARCHAR", "calendar_date": "DATE", "is_trading_day": "BOOLEAN", **LINEAGE,
    },
    "universe": {
        "stock_code": "VARCHAR", "trade_date": "DATE", "bar_present": "BOOLEAN",
        "listed_asof": "BOOLEAN", "is_st": "BOOLEAN", "is_suspended": "BOOLEAN",
        "tradable_for_new_entry": "BOOLEAN", "keep_existing_position": "BOOLEAN", **LINEAGE,
    },
}
KEYS = {
    "daily_prices": ("stock_code", "trade_date"),
    "security_observations": ("stock_code", "raw_batch_id"),
    "status_events": ("event_id",),
    "calendar": ("exchange", "calendar_date"),
    "universe": ("stock_code", "trade_date"),
}
ENDPOINT_TABLES = {
    "get_stock_daily": "daily_prices", "get_stock_detail": "security_observations",
    "get_stock_status_change": "status_events", "get_trade_cal": "calendar",
}


def empty_table(name: str) -> pd.DataFrame:
    """空接口响应仍有稳定类型，DuckDB 可据此建立零行视图。"""
    types = {"VARCHAR": "string", "DOUBLE": "Float64", "DATE": "datetime64[ns]",
             "TIMESTAMPTZ": "datetime64[ns, UTC]", "BOOLEAN": "boolean"}
    return pd.DataFrame({col: pd.Series(dtype=types[kind]) for col, kind in SCHEMAS[name].items()})


def _field(frame: pd.DataFrame, name: str) -> pd.Series:
    return frame[name] if name in frame else pd.Series(pd.NA, index=frame.index, dtype="object")


def _text(values: pd.Series) -> pd.Series:
    return values.astype("string")


def _date(values: pd.Series) -> pd.Series:
    # 仅接受明确日历日期；不把数字误当纳秒，也不猜测 20230101.0。
    def parse(value):
        if pd.isna(value):
            return pd.NaT
        if isinstance(value, (pd.Timestamp, datetime, date)):
            stamp = pd.Timestamp(value)
            return stamp.normalize().tz_localize(None) if stamp.tzinfo else stamp.normalize()
        text = str(value).strip()
        if re.fullmatch(r"\d{8}", text):
            return pd.to_datetime(text, format="%Y%m%d", errors="coerce")
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return pd.to_datetime(text, format="%Y-%m-%d", errors="coerce")
        return pd.NaT
    return pd.to_datetime(values.map(parse), errors="coerce")


def _optional_date(values: pd.Series) -> pd.Series:
    # 已观察到供应商用零日期表示未提供日期；仅视为未知，不能推定永不退市。
    # 只映射已明确的占位，其他非法原值仍拒绝，完整原值保留在 Raw。
    placeholder = values.astype("string").str.strip().isin({"", "0000-00-00", "00000000"})
    known = values.mask(placeholder, pd.NA)
    parsed = _date(known)
    if (known.notna() & parsed.isna()).any():
        raise ValueError("invalid optional business date; preserve and inspect Raw")
    return parsed


def _lineage(result: pd.DataFrame, metadata: dict) -> None:
    batch = metadata.get("batch_id")
    observed = pd.to_datetime(metadata.get("fetched_at"), utc=True, errors="coerce")
    if not isinstance(batch, str) or not batch or pd.isna(observed):
        raise ValueError("batch_id and valid fetched_at are required")
    result["source"] = "pandadata"
    result["raw_batch_id"] = batch
    result["observed_at"] = observed


def _event_id(row: pd.Series) -> str:
    fields = ("stock_code", "announcement_date", "effective_date", "event_type_native",
              "event_name_native", "event_description_native")
    values = {col: None if pd.isna(row[col]) else str(row[col]) for col in fields}
    content = json.dumps(values, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _typed(name: str, frame: pd.DataFrame) -> pd.DataFrame:
    template = empty_table(name)
    result = frame.loc[:, list(SCHEMAS[name])].copy()
    for col in result:
        result[col] = result[col].astype(template[col].dtype)
    # 完全相同的行可幂等去重；同业务键冲突保留，由质量检查显式报错。
    return result.drop_duplicates().reset_index(drop=True)


def normalize(endpoint: str, frame: pd.DataFrame, metadata: dict) -> tuple[str, pd.DataFrame]:
    """不修改原始 DataFrame；无法映射的证据保留在 Raw 并在 Core 报缺失。"""
    if endpoint not in ENDPOINT_TABLES:
        raise ValueError("unsupported endpoint")
    name = ENDPOINT_TABLES[endpoint]
    if frame.empty:
        return name, empty_table(name)
    raw = frame.reset_index(drop=True)
    result = pd.DataFrame(index=raw.index)
    if name != "calendar":
        # 内部代码必须自带后缀。裸代码不根据数字猜交易所，交给质量检查拒绝。
        result["stock_code"] = _text(_field(raw, "symbol")).str.strip().str.upper()
        requested = metadata.get("params", {}).get("symbol")
        if requested:
            symbols = [requested] if isinstance(requested, str) else list(requested)
            allowed = {str(value).strip().upper() for value in symbols}
            if (result.stock_code.notna() & ~result.stock_code.isin(allowed)).any():
                raise ValueError("response contains stock outside requested symbols; inspect Raw")
    if name == "daily_prices":
        result["trade_date"] = _date(_field(raw, "date"))
        for col in ("open", "high", "low", "close"):
            result[col] = pd.to_numeric(_field(raw, col), errors="coerce")
        for native, original in (("volume_native", "volume"), ("amount_native", "amount")):
            result[native] = pd.to_numeric(_field(raw, original), errors="coerce")
        result["trade_status_native"] = _text(_field(raw, "trade_status"))
        for col in ("price_adjustment", "volume_unit", "amount_unit"):
            result[col] = "unknown"
        # 未通过覆盖范围验证前，0/1 等原值不能升级为统一停牌事实。
        result["is_suspended"] = pd.NA
    elif name == "security_observations":
        result["provider_name"] = _text(_field(raw, "name"))
        result["listed_date"] = _optional_date(_field(raw, "listed_date"))
        result["delisted_date"] = _optional_date(_field(raw, "de_listed_date"))
        result["provider_status"] = _text(_field(raw, "status"))
        requested = metadata.get("params", {}).get("date")
        result["requested_asof_date"] = _optional_date(pd.Series([requested] * len(raw)))
        # 参数 date 并不能证明返回的名称、退市日期等字段具有当时可得性。
        result["historical_fields_verified"] = False
    elif name == "status_events":
        result["announcement_date"] = _date(_field(raw, "date"))
        result["effective_date"] = _date(_field(raw, "change_date"))
        result["event_type_native"] = _text(_field(raw, "type"))
        result["event_name_native"] = _text(_field(raw, "name"))
        result["event_description_native"] = _text(_field(raw, "description"))
        # 没有盘中发布时间时，最早次日可用，不能把实施日当信息可得日。
        result["available_at"] = result["announcement_date"] + pd.Timedelta(days=1)
        result["event_id"] = result.apply(_event_id, axis=1)
    else:
        exchange = metadata.get("params", {}).get("exchange")
        if isinstance(exchange, str) and "exchange" in raw:
            returned = raw.exchange.astype("string").str.strip().str.upper()
            if (returned.notna() & returned.ne(exchange.strip().upper())).any():
                raise ValueError("response exchange conflicts with requested exchange; inspect Raw")
        result["exchange"] = exchange if isinstance(exchange, str) else pd.NA
        result["calendar_date"] = _date(_field(raw, "nature_date"))
        native = _text(_field(raw, "is_trade"))
        result["is_trading_day"] = native.map({"0": False, "1": True})
    if name in {"daily_prices", "calendar"}:
        day_column = "trade_date" if name == "daily_prices" else "calendar_date"
        for bound, comparison in (("start_date", "lt"), ("end_date", "gt")):
            requested = metadata.get("params", {}).get(bound)
            if requested is not None:
                boundary = _optional_date(pd.Series([requested])).iloc[0]
                if getattr(result[day_column], comparison)(boundary).any():
                    raise ValueError("response outside requested date range; inspect Raw")
    _lineage(result, metadata)
    return name, _typed(name, result)


def build_universe(daily: pd.DataFrame) -> pd.DataFrame:
    """仅为已观察代码×已观察日期候选网格，绝非全市场历史股票池。"""
    if daily.empty:
        return empty_table("universe")
    required = {"stock_code", "trade_date", "source", "raw_batch_id", "observed_at", "is_suspended"}
    if not required.issubset(daily.columns):
        raise ValueError("daily schema incomplete")
    # 禁止过滤无效代码/日期，否则错误记录可能在构建股票池时悄悄消失。
    if daily.stock_code.isna().any() or daily.trade_date.isna().any():
        raise ValueError("daily contains unknown stock_code or trade_date")
    if not daily.stock_code.astype("string").str.fullmatch(r"\d{6}\.(?:SH|SZ|BJ)").all():
        raise ValueError("daily contains invalid stock_code")
    if daily.duplicated(["stock_code", "trade_date"]).any():
        raise ValueError("daily business keys must be unique before universe construction")
    codes = sorted(daily.stock_code.unique())
    dates = sorted(daily.trade_date.unique())
    grid = pd.MultiIndex.from_product([codes, dates], names=["stock_code", "trade_date"]).to_frame(index=False)
    facts = daily[["stock_code", "trade_date", "is_suspended", "source", "raw_batch_id", "observed_at"]]
    result = grid.merge(facts.assign(bar_present=True), how="left", on=["stock_code", "trade_date"])
    result["bar_present"] = result["bar_present"].fillna(False).astype("boolean")
    result["listed_asof"] = pd.NA
    result["is_st"] = pd.NA
    result["tradable_for_new_entry"] = pd.Series(pd.NA, index=result.index, dtype="boolean")
    # 明确停牌时才能禁止新开仓；缺行不等于停牌，非停牌也不代表可买入。
    result.loc[result.is_suspended.eq(True).fillna(False), "tradable_for_new_entry"] = False
    result["keep_existing_position"] = True
    result["source"] = result["source"].fillna("pandadata")
    result["raw_batch_id"] = result["raw_batch_id"].fillna("derived_candidate_grid")
    result["observed_at"] = result["observed_at"].fillna(daily.observed_at.max())
    return _typed("universe", result)
