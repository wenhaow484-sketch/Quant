"""历史时点检查；未知口径保持 unknown，缺行绝不直接解释为停牌。"""

from dataclasses import dataclass, field
import json

import numpy as np
import pandas as pd

from ..dates import parse_dates
from ..quality import DAILY_COLUMNS, profile_daily


@dataclass
class Findings:
    summary: list = field(default_factory=list)
    details: list = field(default_factory=list)

    def add(self, check, status, message, *, dataset="", count=None, total=None, evidence="", rows=None):
        self.summary.append(dict(check=check, status=status, dataset=dataset, count=count, total=total,
                                 rate=count / total if count is not None and total else None, message=message, evidence=evidence))
        for row in rows or []:
            self.details.append(dict(check=check, status=status, dataset=dataset, evidence=evidence,
                                     detail=json.dumps(row, ensure_ascii=False, default=str)))

    def rule(self, check, mask, frame, *, dataset="", message="", evidence=""):
        mask = mask.fillna(False)
        count = int(mask.sum())
        self.add(check, "FAIL" if count else "PASS", message, dataset=dataset, count=count, total=len(frame),
                 evidence=evidence, rows=frame.loc[mask].reset_index().to_dict("records"))


def canonical(frame, mapping):
    # 只按经审阅的字段映射复制，禁止猜测 date 的公告/实施含义。
    result = pd.DataFrame(index=frame.index)
    for target, source in mapping.items():
        if source and source in frame:
            result[target] = frame[source]
    return result


def check_table(frame, *, required, keys, dates=(), dataset="", findings=None):
    book = findings if findings is not None else Findings()
    missing = sorted(set(required) - set(frame))
    if missing:
        book.add("required_fields", "FAIL" if len(frame) else "UNVERIFIED", f"缺少已约定字段: {missing}", dataset=dataset, rows=[{"missing": missing}])
    if frame.empty:
        book.add("nonempty_response", "UNVERIFIED", "返回空表不能证明历史记录完整，也不能直接解释为数据缺失", dataset=dataset)
        return book
    for column in frame:
        values = frame[column]
        null = values.isna() | values.astype("string").str.strip().eq("").fillna(False)
        book.rule(f"null:{column}", null, frame, dataset=dataset, message="按字段记录空值及空字符串")
    book.rule("duplicate_rows", frame.duplicated(keep=False), frame, dataset=dataset)
    normalized = frame.copy()
    if "stock_code" in frame:
        codes = frame.stock_code.astype("string").str.strip().str.upper()
        book.rule("code_format", ~codes.str.fullmatch(r"\d{6}\.(SH|SZ|BJ)", na=False), frame, dataset=dataset)
        normalized["stock_code"] = codes
    for column in dates:
        if column in frame:
            parsed = parse_dates(frame[column], errors="coerce")
            book.rule(f"date_format:{column}", parsed.isna(), frame, dataset=dataset)
            normalized[column] = parsed
    if set(keys).issubset(frame):
        book.rule("duplicate_keys", normalized.duplicated(list(keys), keep=False), frame, dataset=dataset,
                  message="证券代码大小写/空白和日期格式标准化后比较主键，不静默去重")
    return book


def check_daily(frame, *, dataset, start, end, lifetimes=None, findings=None):
    book = check_table(frame, required=DAILY_COLUMNS, keys=("stock_code", "trade_date"), dates=("trade_date",), dataset=dataset, findings=findings)
    if frame.empty or not set(DAILY_COLUMNS).issubset(frame):
        return book
    clean = frame.copy()
    clean["stock_code"] = clean.stock_code.astype("string").str.strip().str.upper()
    clean["trade_date"] = parse_dates(clean.trade_date, errors="coerce")
    numeric = clean[["open", "high", "low", "close", "volume", "amount"]].apply(pd.to_numeric, errors="coerce")
    clean[numeric.columns] = numeric
    profile = profile_daily(clean)
    book.add("daily_profile", "PASS", json.dumps(profile, ensure_ascii=False), dataset=dataset, total=len(frame))
    book.rule("nonfinite_numeric", pd.Series((~np.isfinite(numeric.to_numpy(dtype=float))).any(axis=1), index=frame.index), frame, dataset=dataset)
    book.rule("negative_numeric", (numeric < 0).any(axis=1), frame, dataset=dataset)
    invalid_ohlc = (numeric.high < numeric[["open", "low", "close"]].max(axis=1)) | (numeric.low > numeric[["open", "high", "close"]].min(axis=1))
    book.rule("ohlc_order", invalid_ohlc, frame, dataset=dataset)
    book.rule("outside_query_range", (clean.trade_date < pd.Timestamp(start)) | (clean.trade_date > pd.Timestamp(end)), frame, dataset=dataset)
    zero = numeric[["open", "high", "low", "close"]].eq(0).any(axis=1) | numeric.volume.eq(0)
    book.add("zero_price_or_volume", "UNVERIFIED" if zero.any() else "PASS", "零价/零量仅是线索，不能据此认定停牌", dataset=dataset,
             count=int(zero.sum()), total=len(frame), rows=frame.loc[zero].to_dict("records"))
    for code, lifetime in (lifetimes or {}).items():
        selected = clean.stock_code.eq(code)
        if lifetime.get("list_date"):
            book.rule("before_listing", selected & clean.trade_date.lt(pd.Timestamp(lifetime["list_date"])), frame, dataset=dataset)
        if lifetime.get("delist_date"):
            book.rule("on_or_after_delisting", selected & clean.trade_date.ge(pd.Timestamp(lifetime["delist_date"])), frame, dataset=dataset)
    return book


def check_st_events(events, *, findings=None, dataset="st_events"):
    book = check_table(events, required=("stock_code", "announcement_date", "effective_date", "status"),
                       keys=("stock_code", "effective_date", "status"), dates=("announcement_date", "effective_date"), dataset=dataset, findings=findings)
    if events.empty or not {"announcement_date", "effective_date", "status"}.issubset(events):
        return book
    announced = parse_dates(events.announcement_date, errors="coerce")
    effective = parse_dates(events.effective_date, errors="coerce")
    book.rule("st_announcement_after_effective", announced > effective, events, dataset=dataset,
              message="晚于实施日的数据不能用于当时决策；需追查公告日期语义")
    unknown = ~events.status.isin(["NORMAL", "ST", "*ST", "DELISTING"])
    book.add("st_unknown_category", "UNVERIFIED" if unknown.any() else "PASS", "事项类别未必是完整状态；未映射动作需单独审阅", dataset=dataset,
             count=int(unknown.sum()), total=len(events), rows=events.loc[unknown].to_dict("records"))
    if "end_date" in events:
        ended = parse_dates(events.end_date, errors="coerce")
        book.rule("st_end_not_after_start", ended.notna() & (ended <= effective), events, dataset=dataset)
    if "stock_code" in events:
        conflicted = events.groupby(["stock_code", "effective_date"], dropna=False).status.transform("nunique") > 1
        book.rule("st_conflicting_state", conflicted, events, dataset=dataset)
    return book


def reconstruct_st(events, code, dates, *, initial_state=None):
    """盘前可见状态：仅用已实施且已公开的事件，日期级公告保守按次日可见。"""
    columns = {"stock_code", "announcement_date", "effective_date", "status"}
    valid = events.copy() if columns.issubset(events) else pd.DataFrame(columns=list(columns))
    valid["effective_date"] = parse_dates(valid.effective_date, errors="coerce")
    valid["announcement_date"] = parse_dates(valid.announcement_date, errors="coerce")
    if "end_date" in valid:
        valid["end_date"] = parse_dates(valid.end_date, errors="coerce")
    valid = valid[valid.stock_code.eq(code)]
    result = []
    for day in pd.to_datetime(dates):
        visible = valid[(valid.effective_date <= day) & (valid.announcement_date < day)].sort_values("effective_date")
        state = initial_state or "unknown"
        if len(visible):
            latest = visible[visible.effective_date.eq(visible.effective_date.max())]
            state = latest.status.iloc[0] if latest.status.nunique() == 1 else "unknown"
            if state not in {"NORMAL", "ST", "*ST", "DELISTING"}:
                state = "unknown"
            if "end_date" in latest and latest.end_date.notna().any() and (latest.end_date.dropna() <= day).any():
                # 区间结束不等于已知恢复正常；撤销需要明确 NORMAL 事件。
                state = "unknown"
        result.append({"stock_code": code, "trade_date": day, "st_state": state})
    return pd.DataFrame(result)


def classify_daily_presence(dates, bars, code, *, trading_days, suspensions=()):
    """calendar 必须来源明确；未提供交易日证据时不得调用此函数推测工作日。"""
    observed = set(parse_dates(bars.loc[bars.stock_code.eq(code), "trade_date"], errors="coerce")) if {"stock_code", "trade_date"}.issubset(bars) else set()
    open_days = set(pd.to_datetime(list(trading_days)))
    rows = []
    for day in pd.to_datetime(dates):
        suspended = any(pd.Timestamp(s["start_date"]) <= day < pd.Timestamp(s["resume_date"]) for s in suspensions if s["stock_code"] == code)
        state = "non_trading_day" if day not in open_days else "documented_suspension" if suspended else "bar_present" if day in observed else "missing_unexplained"
        rows.append({"stock_code": code, "trade_date": day, "classification": state, "bar_present": day in observed})
    return pd.DataFrame(rows)


def check_suspensions(bars, intervals, *, findings=None, dataset="suspensions", status_values=None):
    book = findings if findings is not None else Findings()
    if not {"stock_code", "trade_date", "volume"}.issubset(bars):
        book.add("suspension_consistency", "UNVERIFIED", "缺少日线字段", dataset=dataset)
        return book
    dates = parse_dates(bars.trade_date, errors="coerce")
    for interval in intervals:
        start, resume = pd.Timestamp(interval["start_date"]), pd.Timestamp(interval["resume_date"])
        if resume <= start:
            book.add("suspension_event_order", "FAIL", "复牌必须晚于停牌", dataset=dataset, rows=[interval])
            continue
        selected = bars.stock_code.eq(interval["stock_code"])
        during = selected & dates.ge(start) & dates.lt(resume)
        book.rule("positive_volume_during_suspension", during & pd.to_numeric(bars.volume, errors="coerce").gt(0), bars,
                  dataset=dataset, evidence=interval.get("source_url", ""))
        if "trade_status" in bars and status_values:
            states = bars.trade_status.astype("string").map(status_values)
            book.rule("suspension_flag_disagreement", during & states.ne("suspended").fillna(True), bars, dataset=dataset, evidence=interval.get("source_url", ""))
            book.add("sample_suspension_fill", "PASS" if during.any() else "UNVERIFIED", f"公告停牌区间返回{int(during.sum())}行，零量{int((during & pd.to_numeric(bars.volume, errors='coerce').eq(0)).sum())}行，仅陈述样本行为", dataset=dataset, evidence=interval.get("source_url", ""))
        resumed = selected & dates.eq(resume) & pd.to_numeric(bars.volume, errors="coerce").gt(0)
        book.add("resumption_bar", "PASS" if resumed.any() else "UNVERIFIED", f"{interval['stock_code']} {resume.date()} 复牌日正成交量记录",
                 dataset=dataset, evidence=interval.get("source_url", ""), rows=[] if resumed.any() else [interval])
        book.add("suspension_fill_policy", "UNVERIFIED", f"停牌区间实际返回 {int(during.sum())} 条记录；缺行和零量填充的全市场口径尚未核实", dataset=dataset)
    return book


def compare_fact(fact, observed, book, *, evidence=""):
    """只有明确语义的已观测值可以与公告基准比较。"""
    if observed is None or (isinstance(observed, (str, list, tuple)) and not len(observed)):
        status = "UNVERIFIED"
    else:
        values = observed if isinstance(observed, (list, tuple)) else [observed]
        status = "PASS" if str(fact["expected"]) in [str(v) for v in values] else "FAIL"
    book.add(f"official:{fact['id']}", status, fact["description"], dataset=fact["stock_code"], evidence=evidence or fact["source_url"],
             rows=[fact | {"observed": observed}], count=None)
    return status


def check_pool(pool, detail, *, date, findings=None, dataset="pool", semantics="unknown"):
    book = check_table(pool, required=("stock_code",), keys=("stock_code",), dataset=dataset, findings=findings)
    if pool.empty or "stock_code" not in pool:
        return book
    if "stock_code" not in detail:
        book.add("pool_detail_crosscheck", "UNVERIFIED", "基础信息不可用", dataset=dataset)
        return book
    today = pd.Timestamp(date)
    for _, row in detail.iterrows():
        code = row.stock_code
        present = pool.stock_code.astype("string").str.strip().str.upper().eq(code).any()
        listed = parse_dates(pd.Series([row.get("list_date")]), errors="coerce").iloc[0]
        delisted = parse_dates(pd.Series([row.get("delist_date")]), errors="coerce").iloc[0]
        impossible = (pd.notna(listed) and today < listed) or (pd.notna(delisted) and today >= delisted)
        status = "FAIL" if impossible and present else "UNVERIFIED"
        if semantics == "listed" and pd.notna(listed) and today >= listed and not impossible:
            status = "PASS" if present else "FAIL"
        book.add("pool_sample_membership", status, "在售列表与在市主表口径未证实时，不把缺席认定为幸存者偏差", dataset=dataset,
                 rows=[{"date": date, "stock_code": code, "present": bool(present), "list_date": str(listed), "delist_date": str(delisted), "semantics": semantics}])
    suffix = pool.stock_code.astype("string").str.extract(r"\.(SH|SZ|BJ)$", expand=False).value_counts().to_dict()
    book.add("observed_exchange_counts", "UNVERIFIED", json.dumps(suffix), dataset=dataset)
    return book
