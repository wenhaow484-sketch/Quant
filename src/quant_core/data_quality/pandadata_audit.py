"""小样本审计编排、不可覆盖的原始响应与可追溯报告。"""

from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pandas as pd

from ..config import PROJECT_ROOT, load_settings
from ..data_sources.pandadata import PandaDataClient, SECRET_KEY, load_credentials, scrub
from ..dates import parse_dates
from .checks import (Findings, canonical, check_daily, check_pool, check_st_events,
                     check_suspensions, check_table, classify_daily_presence, compare_fact, reconstruct_st)


LOCAL_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")
SAMPLES = ("002411.SZ", "000001.SZ")
RULE_VERSION = "pandadata-audit-v1"


def now():
    return datetime.now(LOCAL_TZ)


def dump_new(path, value):
    with Path(path).open("x", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, default=str, allow_nan=False)


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def git_info():
    def read(*args):
        result = subprocess.run(["git", "-C", str(PROJECT_ROOT), *args], capture_output=True, text=True, encoding="utf-8", timeout=10)
        return result.stdout.strip() if result.returncode == 0 else "unavailable"
    return {"commit": read("rev-parse", "HEAD"), "branch": read("branch", "--show-current"), "working_tree": read("status", "--porcelain")}


def call_plan(start, end):
    """只允许指定的两只股票；历史名单查询是少量时点元数据，不是全市场行情下载。"""
    start, end = date.fromisoformat(start), date.fromisoformat(end)
    if start < date(2021, 1, 1) or end > now().date() or start > end or end.year > 2026:
        raise ValueError("研究范围必须位于 2021-01-01 至本次实际日期（不晚于2026年底）")
    calls = []
    for year in range(start.year, end.year + 1):
        left, right = max(start, date(year, 1, 1)), min(end, date(year, 12, 31))
        for code in SAMPLES:
            calls.append((f"daily_{code}_{year}", "get_stock_daily", dict(symbol=[code], start_date=left.strftime("%Y%m%d"), end_date=right.strftime("%Y%m%d"), st=True)))
        calls.append((f"calendar_{year}", "get_trade_cal", dict(start_date=left.strftime("%Y%m%d"), end_date=right.strftime("%Y%m%d"), exchange="SH")))
    dates = ["20210104", "20220104", "20220701", "20230504", "20230619", "20230711", "20230712", "20240102", "20250102", "20260105"]
    dates = [d for d in dates if start.strftime("%Y%m%d") <= d <= end.strftime("%Y%m%d")]
    # 最近一个工作日只是查询日期候选；是否交易日以实际日历核验。
    recent = end
    while recent.weekday() > 4:
        recent -= timedelta(days=1)
    if recent >= start:
        dates = sorted(set(dates + [recent.strftime("%Y%m%d")]))
    calls.append(("detail_current", "get_stock_detail", dict(symbol=list(SAMPLES), status=None)))
    for day in dates:
        calls.append((f"detail_{day}", "get_stock_detail", dict(symbol=list(SAMPLES), date=day, status=None)))
    calls.append(("events", "get_stock_status_change", dict(symbol=list(SAMPLES), start_date="19900101", end_date=end.strftime("%Y%m%d"))))
    if dates:
        calls.append(("historical_pool", "get_trade_list", dict(date=dates, exchange="SH")))
    return calls


def _merge(frames):
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def error_recovered(call, calls):
    retries = [c for c in calls if c.get("retry_of") == call["id"] and c["status"] == "PASS"]
    if call["method"] == "get_trade_list" and isinstance(call["params"].get("date"), list):
        return set(call["params"]["date"]).issubset({c["params"]["date"] for c in retries})
    return bool(retries)


def raw_payload(frame, call, secrets):
    safe = frame.copy() if frame is not None else None
    if safe is not None:
        for col in safe:
            if SECRET_KEY.search(str(col)):
                safe[col] = "[REDACTED]"
    return scrub({"call": call, "frame": json.loads(safe.to_json(orient="split", date_format="iso")) if safe is not None else None,
                  "dtypes": {str(k): str(v) for k, v in frame.dtypes.items()} if frame is not None else {}}, secrets)


def analyze(responses, calls, schema, reference, start, end, book):
    successful = {c["id"]: c for c in calls if c["status"] == "PASS"}
    daily = []
    for key, frame in responses.items():
        if key.startswith("daily_"):
            bars = canonical(frame, schema["daily"])
            params = successful[key]["params"]
            check_daily(bars, dataset=key, start=pd.Timestamp(params["start_date"]), end=pd.Timestamp(params["end_date"]),
                        lifetimes=reference["lifetimes"], findings=book)
            expected_code = params["symbol"][0]
            if "stock_code" in bars:
                book.rule("unexpected_symbol", ~bars.stock_code.eq(expected_code), bars, dataset=key)
            daily.append(bars)
    bars = _merge(daily)
    detail = canonical(responses.get("detail_current", pd.DataFrame()), schema["detail"])
    if not detail.empty:
        check_table(detail, required=("stock_code", "list_date", "delist_date"), keys=("stock_code",), dataset="detail_current", findings=book)
        for col in ("list_date", "delist_date"):
            if col not in detail:
                book.add(f"detail_{col}_semantics", "UNVERIFIED", "尚无已核验字段映射；不猜测上市/摘牌日期", dataset="detail_current")
    events = canonical(responses.get("events", pd.DataFrame()), schema["events"])
    if "status" in events:
        events["status"] = events.status.astype("string").map(schema.get("st_values", {})).fillna("unknown")
    check_st_events(events, findings=book)
    if "events" in responses and "type" in responses["events"]:
        raw_types = responses["events"]["type"].astype("string").value_counts().to_dict()
        book.add("st_event_type_inventory", "UNVERIFIED", json.dumps(raw_types, ensure_ascii=False), dataset="events")
    if not bars.empty:
        check_suspensions(bars, reference["suspensions"], findings=book, status_values=schema.get("trade_status_values"))
    profiles = []
    if {"stock_code", "trade_date"}.issubset(bars):
        for code in SAMPLES:
            sample = bars[bars.stock_code.eq(code)]
            dates = parse_dates(sample.trade_date, errors="coerce")
            profiles.append({"stock_code": code, "rows": len(sample), "date_min": str(dates.min().date()) if dates.notna().any() else None,
                             "date_max": str(dates.max().date()) if dates.notna().any() else None,
                             "zero_volume_rows": int(pd.to_numeric(sample.volume, errors="coerce").eq(0).sum()) if "volume" in sample else None})
    calendar_parts = []
    for key, raw in responses.items():
        if key.startswith("calendar_"):
            part = canonical(raw, schema["calendar"])
            check_table(part, required=("trade_date", "is_trading_day"), keys=("trade_date",), dates=("trade_date",), dataset=key, findings=book)
            calendar_parts.append(part)
    calendar = _merge(calendar_parts)
    daily_dates = parse_dates(bars.trade_date, errors="coerce") if "trade_date" in bars else pd.Series(dtype="datetime64[ns]")
    observations = []
    if {"trade_date", "is_trading_day"}.issubset(calendar) and not calendar.empty:
        cd = parse_dates(calendar.trade_date, errors="coerce")
        flags = pd.to_numeric(calendar.is_trading_day, errors="coerce")
        book.rule("calendar_flag_domain", ~flags.isin([0, 1]), calendar, dataset="calendar")
        book.rule("calendar_duplicate_dates", cd.duplicated(keep=False), calendar, dataset="calendar")
        expected_dates = set(pd.date_range(start, end))
        missing_calendar = expected_dates - set(cd.dropna())
        book.add("calendar_date_coverage", "UNVERIFIED" if missing_calendar else "PASS", "自然日必须有明确开闭市标记", dataset="calendar", count=len(missing_calendar), total=len(expected_dates), rows=[{"date": str(d.date())} for d in sorted(missing_calendar)])
        if not missing_calendar and flags.isin([0, 1]).all() and not cd.duplicated().any():
            trading = set(cd[flags.eq(1)])
            for code in SAMPLES:
                last = reference["lifetimes"].get(code, {}).get("delist_date")
                right = min(pd.Timestamp(end), pd.Timestamp(last) - pd.Timedelta(days=1)) if last else pd.Timestamp(end)
                obs = classify_daily_presence(pd.date_range(start, right), bars, code, trading_days=trading, suspensions=reference["suspensions"])
                unexplained = obs.classification.eq("missing_unexplained")
                book.add("daily_coverage", "UNVERIFIED" if unexplained.any() else "PASS", "按供应商 SH 日历及已核实停牌区间核对；SH 日历不能自动证明 SZ/BJ 全历史日历",
                         dataset=code, count=int(unexplained.sum()), total=int(obs.classification.ne("non_trading_day").sum()), rows=obs.loc[unexplained].astype(str).to_dict("records"))
                observations.extend(obs.astype(str).to_dict("records"))
                if "stock_code" in bars:
                    book.rule("bar_on_closed_day", bars.stock_code.eq(code) & daily_dates.notna() & ~daily_dates.isin(trading), bars, dataset=code)
    else:
        book.add("daily_coverage", "UNVERIFIED", "交易日历或已核实字段不足，不用工作日历代替交易日历")
    pool_responses = [f for k, f in responses.items() if k == "historical_pool" or k.startswith("historical_pool_")]
    raw_pool = _merge(pool_responses) if pool_responses else None
    pool_profiles = []
    if raw_pool is not None:
        pool = canonical(raw_pool, schema["pool"])
        if "trade_date" not in pool:
            book.add("historical_pool_date", "UNVERIFIED", "股票池未返回可定位的历史日期，无法核对每个时点")
        else:
            check_table(pool, required=("stock_code", "trade_date"), keys=("stock_code", "trade_date"), dates=("trade_date",), dataset="historical_pool", findings=book)
            pool_dates = sorted({d for c in calls if c["id"].startswith("historical_pool") and c["status"] == "PASS" for d in (c["params"]["date"] if isinstance(c["params"]["date"], list) else [c["params"]["date"]])})
            for day in pool_dates:
                selected = pool[parse_dates(pool.trade_date, errors="coerce").eq(pd.Timestamp(day))]
                historic = canonical(responses.get(f"detail_{day}", pd.DataFrame()), schema["detail"])
                check_pool(selected, historic if not historic.empty else detail, date=day, findings=book, dataset=f"pool_{day}")
                if "stock_code" in selected:
                    codes = set(selected.stock_code)
                    pool_profiles.append({"date": day, "rows": len(selected), "002411.SZ": "002411.SZ" in codes, "000001.SZ": "000001.SZ" in codes,
                                          "exchange_counts": selected.stock_code.astype("string").str.extract(r"\.(SH|SZ|BJ)$", expand=False).value_counts().to_dict()})
                    if day == "20230504":
                        # 审计目标是完整在市池；不冒充供应商“在售”接口的业务合同。
                        book.add("pool_all_listed_requirement", "PASS" if "002411.SZ" in codes else "FAIL", "2023-05-04 必康仍在市且停牌，在售列表不含它，不能直接用作完整在市池",
                                 dataset="historical_pool", evidence=reference["suspensions"][-1]["source_url"], rows=[{"date": day, "code": "002411.SZ", "present": "002411.SZ" in codes}])
                    if day == "20220701":
                        book.add("pool_st_sample", "PASS" if "002411.SZ" in codes else "UNVERIFIED", "实施*ST当日在售名单的样本成员核对", dataset="historical_pool", rows=[{"date": day, "code": "002411.SZ", "present": "002411.SZ" in codes}])
                    if day == "20210104":
                        book.add("pool_later_delisted_sample", "PASS" if "002411.SZ" in codes else "UNVERIFIED", "后来退市样本在早期历史在售名单中的保留情况；不外推全市场", dataset="historical_pool", rows=[{"date": day, "code": "002411.SZ", "present": "002411.SZ" in codes}])
    for key, raw in responses.items():
        if key.startswith("detail_") and key != "detail_current":
            historic = canonical(raw, schema["detail"])
            check_table(historic, required=("stock_code", "list_date"), keys=("stock_code",), dates=("list_date",), dataset=key, findings=book)
            if "delist_date" in historic:
                future = parse_dates(historic.delist_date, errors="coerce") > pd.Timestamp(key.removeprefix("detail_"))
                book.add("future_delisting_metadata", "UNVERIFIED" if future.any() else "PASS", "date过滤不等于字段历史版本；未来摘牌日不得直接进入当时特征", dataset=key,
                         count=int(future.sum()), total=len(historic), rows=historic.loc[future].to_dict("records"))
    fact_results = []
    for fact in reference["facts"]:
        observed = None
        kind, code = fact["kind"], fact["stock_code"]
        selected = bars.stock_code.eq(code) if "stock_code" in bars else pd.Series(dtype=bool)
        if kind in {"resume", "last_trade"} and {"stock_code", "trade_date", "volume"}.issubset(bars):
            actual = daily_dates[selected & pd.to_numeric(bars.volume, errors="coerce").gt(0)]
            if kind == "resume":
                # 只证明公告复牌日有成交，不能证明停牌前后所有状态完整。
                observed = [str(d.date()) for d in actual.dropna()]
            elif len(actual) and all(c["status"] == "PASS" for c in calls if c["id"].startswith(f"daily_{code}_")):
                observed = str(actual.max().date())
        elif kind == "delist_date" and {"stock_code", "delist_date"}.issubset(detail):
            observed = [str(d.date()) for d in parse_dates(detail.loc[detail.stock_code.eq(code), "delist_date"], errors="coerce").dropna()]
        elif kind == "st_effective" and {"stock_code", "effective_date", "status"}.issubset(events):
            observed = [str(d.date()) for d in parse_dates(events.loc[events.stock_code.eq(code) & events.status.eq("*ST"), "effective_date"], errors="coerce").dropna()]
        elif kind in {"suspend", "suspension_day"} and {"stock_code", "trade_date", "trade_status"}.issubset(bars) and schema.get("trade_status_values"):
            values = bars.trade_status.astype("string").map(schema["trade_status_values"])
            state = pd.DataFrame({"date": daily_dates[selected], "suspended": values[selected].eq("suspended")}).sort_values("date")
            if kind == "suspend":
                state = state[state.suspended & ~state.suspended.shift(1, fill_value=False)]
            else:
                state = state[state.suspended]
            observed = [str(d.date()) for d in state.date.dropna()]
        elif kind == "list_date" and {"stock_code", "list_date"}.issubset(detail):
            observed = [str(d.date()) for d in parse_dates(detail.loc[detail.stock_code.eq(code), "list_date"], errors="coerce").dropna()]
        elif kind == "historical_name":
            hist = canonical(responses.get("detail_" + fact["query_date"].replace("-", ""), pd.DataFrame()), schema["detail"])
            if {"stock_code", "name"}.issubset(hist):
                observed = hist.loc[hist.stock_code.eq(code), "name"].astype(str).tolist()
        elif kind == "st_announcement" and {"stock_code", "announcement_date", "status"}.issubset(events):
            observed = [str(d.date()) for d in parse_dates(events.loc[events.stock_code.eq(code) & events.status.eq("*ST"), "announcement_date"], errors="coerce").dropna()]
        elif kind == "delisting_sessions" and {"stock_code", "trade_date", "volume"}.issubset(bars):
            in_period = selected & daily_dates.ge(pd.Timestamp("2023-06-19")) & daily_dates.le(pd.Timestamp("2023-07-11"))
            observed = str(int((in_period & pd.to_numeric(bars.volume, errors="coerce").gt(0)).sum()))
        status = compare_fact(fact, observed, book)
        fact_results.append(fact | {"status": status, "observed": observed})
    st_daily = []
    for code in SAMPLES:
        removed = reference["lifetimes"].get(code, {}).get("delist_date")
        right = min(pd.Timestamp(end), pd.Timestamp(removed) - pd.Timedelta(days=1)) if removed else pd.Timestamp(end)
        st_daily.extend(reconstruct_st(events, code, pd.date_range(start, right)).astype(str).to_dict("records"))
    for code in SAMPLES:
        retained = "stock_code" in bars and bars.stock_code.eq(code).any()
        calls_ok = all(c["status"] == "PASS" for c in calls if c["id"].startswith(f"daily_{code}_"))
        book.add("sample_history_returned", "PASS" if retained else "UNVERIFIED", "仅证明本次指定证券返回了部分日线；完整性须结合覆盖率与事件逐项判断", dataset=code)
        book.add("sample_requests_completed", "PASS" if calls_ok else "UNVERIFIED", "所有请求成功仍不等于数据完整", dataset=code)
    for check, message in [
        ("historical_st_initial_state", "研究起点之前已处于ST的证券必须有事件前史或可得的种子快照；未知初始状态不填 NORMAL"),
        ("trade_status_semantics", "trade_status 枚举、停牌填充、非交易日与缺失的供应商口径尚待官方字段文档及样本对照"),
        ("pool_business_semantics", "get_trade_list 的在售是否包含停牌/风险警示/后来退市股票，不能仅从函数名称判断"),
        ("all_market_survivorship", "两只深市样本和有限名单日期不能证明沪深北全市场没有幸存者偏差"),
        ("point_in_time_availability", "历史date过滤不证明当时可得；公告公开时刻、历史ST类别、行业/ST/上市信息修订和快照回填均须核验"),
        ("backtest_execution", "涨跌停、成交约束、费用、公司行为、复权与量额单位、退市处置及标签边界未完成交易级验证"),
    ]:
        book.add(check, "UNVERIFIED", message)
    return {"facts": fact_results, "st_daily": st_daily, "presence": observations, "profiles": profiles, "pool_profiles": pool_profiles}


def write_reports(run, manifest, book, analysis, secrets):
    summary = scrub(book.summary, secrets)
    details = scrub(book.details, secrets)
    pd.DataFrame(summary, columns=["check", "status", "dataset", "count", "total", "rate", "message", "evidence"]).to_csv(run / "audit_summary.csv", index=False, encoding="utf-8-sig", mode="x")
    quality = [r for r in summary if not r["check"].startswith(("official:", "api:"))]
    pd.DataFrame(quality).to_csv(run / "data_quality_report.csv", index=False, encoding="utf-8-sig", mode="x")
    pd.DataFrame(details, columns=["check", "status", "dataset", "evidence", "detail"]).to_csv(run / "discrepancy_report.csv", index=False, encoding="utf-8-sig", mode="x")
    dump_new(run / "evidence_comparisons.json", scrub(analysis.get("facts", []), secrets))
    dump_new(run / "sample_profiles.json", scrub({"daily": analysis.get("profiles", []), "pool": analysis.get("pool_profiles", [])}, secrets))
    for name in ("st_daily", "presence"):
        if analysis.get(name):
            pd.DataFrame(analysis[name]).to_csv(run / f"{name}.csv", index=False, encoding="utf-8-sig", mode="x")
    calls = manifest["calls"]
    successful = sum(c["status"] == "PASS" for c in calls)
    failed = sum(c["status"] == "ERROR" for c in calls)
    status_counts = pd.Series([r["status"] for r in summary]).value_counts().to_dict()
    def history_answer(code):
        match = [r for r in summary if r["check"] == "sample_history_returned" and r["dataset"] == code]
        return "PASS（仅确认返回部分样本日线，完整覆盖另核验）" if match and match[0]["status"] == "PASS" else "UNVERIFIED（未取得充分样本证据）"
    lines = ["# PandaData 历史 A 股数据审计报告", "", f"运行：{manifest['run_id']}，{manifest['started_at']}；模式：{manifest['mode']}。",
             f"范围：{manifest['start']}—{manifest['end']}；行情仅 002411.SZ / 000001.SZ；历史名单是有限日期元数据。",
             "研究目标是2021—2026年，但本次不会查询实际运行日之后的数据，2026年全年尚未结束。", "",
             "## 阶段性结论", "", "**总体 UNVERIFIED：尚不能认定适用于2021—2026年全A股XGBoost历史回测。**", "",
             f"1. 是否保留已退市股票历史数据？{history_answer('002411.SZ')}。单一样本不能外推全市场。",
             "2. 是否准确还原历史ST？本例公告日/实施日对照见下表；全市场能力 UNVERIFIED。撤销与研究起点初始状态未完成实样验证，未知不填正常。",
             "3. 是否准确判断历史停复牌？本例标记、零量填充及复牌日成交已逐项对照；全市场能力 UNVERIFIED。缺行情绝不直接认定停牌。",
             "4. 能否建立无明显幸存者偏差的股票池？UNVERIFIED。当前在售列表能否作为完整在市池见下列FAIL；不能用当前名单倒推历史。",
             "5. 现存风险：字段语义/单位/复权、历史快照回填、公告可得时刻、停牌缺行与占位、上市/摘牌边界、沪深北覆盖，以及交易执行约束。",
             "6. 是否适合全A股XGBoost研究？目前只能做受限样本的探索和接口审计，不能视为可信历史训练/回测数据。", "",
             "## 执行和证据", "", f"SDK 检查：{manifest['sdk_probe'].get('status')}；版本：{manifest['sdk_probe'].get('sdk_version', 'unknown')}。",
             f"认证结果：{manifest['authentication'].get('status')} / {manifest['authentication'].get('category')}。",
             f"证据链中的数据调用：成功 {successful}，ERROR {failed}，未验证 {len(calls)-successful-failed}；本次运行新增远程尝试 {sum(c.get('remote_attempted', False) for c in calls)}。",
             f"本次重放来源：{manifest.get('source_run', '无；本次直接执行接口')}。重放只读已有响应，不将其计为新API测试。",
             f"已通过缩小请求恢复的历史错误：{sum(error_recovered(c, calls) for c in calls if c['status']=='ERROR')}；保留原ERROR记录以供追溯。认证传输：{manifest['authentication'].get('transport', 'unknown')}。",
             f"检查状态计数：{status_counts}。计数只是检查项数，不是全市场覆盖率。",
             "PASS只针对具体证据及检查；FAIL是证据证明的不符合项；UNVERIFIED是证据不足；ERROR是执行失败。", "",
             "### 样本概况", "", "|证券|行数|首日|末日|零量行|", "|---|---|---|---|---|"]
    for profile in analysis.get("profiles", []):
        lines.append(f"|{profile['stock_code']}|{profile['rows']}|{profile['date_min']}|{profile['date_max']}|{profile['zero_volume_rows']}|")
    lines += ["", "### 影响回测的发现", ""]
    findings = [r for r in summary if r["status"] in {"FAIL", "ERROR"}]
    for row in findings:
        lines.append(f"- {row['status']} `{row['check']}`：{row['message']}。证据：{row['evidence']}。")
    if not findings:
        lines.append("当前未形成FAIL/ERROR；这不等于全市场通过。")
    lines += ["", "### 历史在售名单", "", "|日期|总数|必康退在名单|平安银行在名单|交易所后缀计数|", "|---|---|---|---|---|"]
    for item in analysis.get("pool_profiles", []):
        lines.append(f"|{item['date']}|{item['rows']}|{item['002411.SZ']}|{item['000001.SZ']}|{item['exchange_counts']}|")
    lines += ["", "名单缺席不能单独认定幸存者偏差；本例停牌日被排除、复牌后恢复，提示其更接近可交易集合。所查日期未见BJ代码，不能证明所有PandaData接口均不支持BJ。", "",
              "### 接口记录", "", "|调用|状态|类别|行数|", "|---|---|---|---|"]
    for c in calls:
        lines.append(f"|{c['id']}|{c['status']}|{c.get('category', '')}|{c.get('rows', '')}|")
    lines += ["", "### 权威事件与供应商数据对照", "", "公告事实本身已由研究者阅读。下表状态表示 PandaData 与事实的对照；公告读到不等于供应商通过。", "",
              "|事件|公告基准|实际观测|对照状态|来源|", "|---|---|---|---|---|"]
    for fact in analysis.get("facts", []):
        actual = fact.get("observed")
        if isinstance(actual, list):
            actual = fact["expected"] if str(fact["expected"]) in [str(v) for v in actual] else ", ".join(str(v) for v in actual[:3])
        lines.append(f"|{fact['description']}|{fact['expected']}|{actual if actual is not None else '未取得'}|{fact['status']}|[公告]({fact['source_url']})|")
    lines += ["", "### SDK 的实际业务边界", "",
              "本地1.0.4支持 get_stock_detail(date=...)；get_trade_list/get_trade_cal 的 exchange 验证器只接受 SH/HK/US，显式SZ/BJ被本地拒绝。",
              "这不能证明默认SH只含上交所，也不能证明北交所完全不支持；须检视返回代码后缀和独立历史分母。",
              "安装SDK及[供应商官网](https://www.pandaaiquant.com/docs/data)所链接的[API参考](https://github.com/quantskills/skill-pandadata-api/blob/main/references/api-docs.md)已核对；参考索引对应旧SDK0.0.12，历史date等新增参数以本地1.0.4为准。",
              "文档明确事件date为信息发布日期、change_date为实施日；type包含部分撤销/叠加事项，不能把所有撤销直接填正常。日线trade_status=0仅明确表示未停牌，其他值不能一概假定停牌。",
              "原始响应是SDK返回的DataFrame，不是HTTP报文；SDK可能过滤内部列或UNKNOWN记录。", "",
              "## 方法及限制", "", "日线粒度为证券×交易日。复用 quant_core.dates.parse_dates 与 quality.profile_daily；记录空值、规范后重复、日期/代码、数值、上市摘牌边界与事件差异。",
              "ST按事件实施日与公告可见日共同约束；日期级公告保守从次日可见，区间结束不自动填正常；只以撤销事件确定恢复正常。",
              "报告使用的公告基准属于事后核验资料，不能直接变为当时可用特征。SH交易日历仅作供应商内部核对，不能替代SZ/BJ官方日历。",
              "schema未核验的字段保持未映射；结构PASS不代表语义可靠。discrepancy_report保存逐条异常及关键事件证据（也含PASS/UNVERIFIED对照），data_quality_report保存计数和比例。",
              "原始响应逐调用落盘，单个接口错误不会丢弃前面的结果；程序中断会尽力输出已完成报告。每个目录及文件独占新建，不覆盖数据库或既有行情。", "",
              "## 下一阶段", "", "暂不自动进入全市场下载。先解决认证/权限/字段定义与本样本FAIL、ERROR及关键UNVERIFIED，再申请有限分层扩样：沪深北、不同退市类型、ST撤销、跨研究起点ST和长停牌。",
              "取得官方年度历史证券名单与退市清单后，先做名单覆盖率及逐年分母核对，再确定行情下载预算；只有用户批准后执行。", "",
              "## 追溯文件", "", "audit_manifest.json 记录时间、解释器、SDK函数签名及源码哈希、代码提交/工作区、参数、错误类别与文件SHA256。",
              "raw/ 下每次调用独立JSON保留列、行、原索引和dtype（业务数据仅作必要凭据脱敏）；reference.json与schema.json是本次输入快照。"]
    with (run / "audit_report.md").open("x", encoding="utf-8") as handle:
        handle.write(scrub("\n".join(lines) + "\n", secrets))
    manifest["finished_at"] = now().isoformat()
    manifest["checks"] = {str(k): int(v) for k, v in status_counts.items()}
    manifest["files"] = {str(p.relative_to(run)).replace("\\", "/"): digest(p) for p in run.rglob("*") if p.is_file()}
    dump_new(run / "audit_manifest.json", scrub(manifest, secrets))


def run_audit(*, config_path=None, live=False, write=False, start="2021-01-01", end=None, schema_path=None, replay=None, retry_errors=False, client=None, progress=print):
    end = end or now().date().isoformat()
    plan = call_plan(start, end)
    settings = load_settings(config_path)
    if not write:
        return {"dry_run": True, "output_root": str(settings.pandadata_reports), "planned_calls": len(plan), "samples": SAMPLES, "network": False}
    run_id = now().strftime("%Y%m%d_%H%M%S_%f")
    run = settings.pandadata_reports / run_id
    run.mkdir(parents=True, exist_ok=False)
    (run / "raw").mkdir()
    schema_path = Path(schema_path) if schema_path else PROJECT_ROOT / "config/pandadata_schema.example.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    reference = json.loads((PROJECT_ROOT / "config/pandadata_reference.json").read_text(encoding="utf-8"))
    dump_new(run / "schema.json", schema)
    dump_new(run / "reference.json", reference)
    adapter = client or PandaDataClient()
    manifest = dict(run_id=run_id, started_at=now().isoformat(), timezone="Asia/Shanghai", mode="replay_retry_errors" if replay and retry_errors else "replay" if replay else "live" if live else "offline_probe",
                    start=start, end=end, samples=SAMPLES, rule_version=RULE_VERSION, python=sys.version, executable=sys.executable,
                    program=git_info(), sdk_probe=adapter.probe, authentication={"status": "UNVERIFIED", "category": "not_requested"}, calls=[],
                    data_contract={"price_adjustment": "unknown", "volume_unit": "unknown", "amount_unit": "unknown", "exchange_timezone": "Asia/Shanghai", "historical_availability": "unknown", "suspension_fill": "verify_against_announcements"},
                    source_hashes={str(p.relative_to(PROJECT_ROOT)): digest(p) for p in [*sorted((PROJECT_ROOT / "src/quant_core/data_quality").glob("*.py")), *sorted((PROJECT_ROOT / "src/quant_core/data_sources").glob("*.py")), PROJECT_ROOT / "src/quant_core/config.py", PROJECT_ROOT / "scripts/data_audit/audit_pandadata.py", schema_path] if p.is_relative_to(PROJECT_ROOT)})
    book, responses, analysis = Findings(), {}, {}
    try:
        if replay:
            origin = Path(replay).resolve()
            previous = json.loads((origin / "audit_manifest.json").read_text(encoding="utf-8"))
            if previous["start"] != start or previous["end"] != end:
                raise ValueError("replay 日期范围必须与原运行一致")
            manifest["source_run"] = str(origin)
            manifest["source_manifest_sha256"] = digest(origin / "audit_manifest.json")
            manifest["authentication"] = previous["authentication"] | {"replayed": True}
            for call in previous["calls"]:
                path = origin / "raw" / f"{call['id']}.json"
                if digest(path) != previous["files"][f"raw/{call['id']}.json"]:
                    raise ValueError("raw 文件哈希不符")
                payload = json.loads(path.read_text(encoding="utf-8"))
                dump_new(run / "raw" / path.name, payload)
                manifest["calls"].append(call | {"remote_attempted": False, "replayed": True, "original_remote_attempted": call.get("original_remote_attempted", call.get("remote_attempted", False))})
                if payload.get("frame") is not None:
                    saved = payload["frame"]
                    responses[call["id"]] = pd.DataFrame(saved["data"], columns=saved["columns"], index=saved["index"])
            if retry_errors:
                manifest["authentication"] = adapter.authenticate(load_credentials(config_path))
                for old in previous["calls"]:
                    if old["status"] != "ERROR":
                        continue
                    # 大批日期名单超时后缩小到单日，已成功的行情不再下载。
                    pieces = old["params"]["date"] if old["method"] == "get_trade_list" and isinstance(old["params"].get("date"), list) else [None]
                    for day in pieces:
                        key = old["id"] + "_" + (day or "retry")
                        params = old["params"] | ({"date": day} if day else {})
                        frame, record = adapter.call(old["method"], params)
                        record = record | {"id": key, "retry_of": old["id"], "recorded_at": now().isoformat()}
                        dump_new(run / "raw" / f"{key}.json", raw_payload(frame, record, adapter.secrets))
                        manifest["calls"].append(record)
                        if frame is not None:
                            responses[key] = frame
                        progress(f"{key}: {record['status']} / rows={record.get('rows', '-')}", flush=True)
        else:
            if live:
                manifest["authentication"] = adapter.authenticate(load_credentials(config_path))
            for key, method, params in plan:
                frame, call = adapter.call(method, params) if live else (None, dict(method=method, params=params, remote_attempted=False, status="UNVERIFIED", category="offline_mode"))
                call = call | {"id": key, "recorded_at": now().isoformat()}
                dump_new(run / "raw" / f"{key}.json", raw_payload(frame, call, adapter.secrets))
                manifest["calls"].append(call)
                if frame is not None:
                    responses[key] = frame
                progress(f"{key}: {call['status']} / {call.get('category', '')} / rows={call.get('rows', '-')}", flush=True)
        for call in manifest["calls"]:
            book.add(f"api:{call['id']}", call["status"], call.get("category", ""), dataset=call["method"], evidence=f"raw/{call['id']}.json")
        for stage in ("analysis",):
            try:
                analysis = analyze(responses, manifest["calls"], schema, reference, start, end, book)
            except Exception as exc:
                book.add(stage, "ERROR", f"质量检查异常类型 {type(exc).__name__}；原始响应已保留")
                analysis = {"facts": [f | {"status": "UNVERIFIED", "observed": None} for f in reference["facts"]]}
    except (Exception, KeyboardInterrupt) as exc:
        book.add("run_interrupted", "ERROR", f"运行未完成，异常类型 {type(exc).__name__}；已完成响应保留")
        analysis = {"facts": [f | {"status": "UNVERIFIED", "observed": None} for f in reference["facts"]]}
    finally:
        book.add("sdk_import", adapter.probe["status"], "本地SDK导入与签名检查，不等于在线接口成功")
        book.add("authentication", manifest["authentication"]["status"], manifest["authentication"].get("category", ""))
        write_reports(run, manifest, book, analysis, adapter.secrets)
    return {"report_dir": str(run), "status": "UNVERIFIED", "checks": manifest["checks"], "api_errors": sum(c["status"] == "ERROR" for c in manifest["calls"]),
            "unresolved_api_errors": sum(c["status"] == "ERROR" and not error_recovered(c, manifest["calls"]) for c in manifest["calls"]),
            "analysis_errors": sum(r["status"] == "ERROR" and not r["check"].startswith("api:") for r in book.summary)}
