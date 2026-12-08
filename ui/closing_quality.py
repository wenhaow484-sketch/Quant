"""Read a published daily closing release and inspect one field for one date."""

import pandas as pd
import streamlit as st

from ui.report_layout import count, facts, grid_table, section
from ui.report_sources import SOURCE_ERRORS, source_issue


FIELDS = {
    "close": "收盘价（元）", "open": "开盘价（元）", "high": "最高价（元）", "low": "最低价（元）",
    "volume_shares": "成交量（股）", "amount_cny": "成交额（元）", "market_cap_cny": "供应商日市值（元）",
    "ep": "归母盈利收益率 EP", "bp": "账面市值比 BP",
    "pre_close": "昨收价（元）", "open_post": "后复权开盘价", "close_post": "后复权收盘价",
    "limit_up": "涨停价（元）", "limit_down": "跌停价（元）", "trade_status_native": "交易状态",
    "is_st": "ST 状态", "is_suspended": "停牌状态",
}
COVERAGE = {
    "price_complete": "开高低收齐全", "volume_amount_complete": "成交量额齐全", "cap_complete": "有供应商日市值",
    "finance_checked": "已核对财务披露", "ep_complete": "可计算 EP", "bp_complete": "可计算 BP",
}
CAP_REASONS = {
    "missing": "缺少供应商日市值", "invalid": "供应商日市值无效", "conflict": "供应商日市值来源冲突",
    "absent_after_two_later_checks": "已在两个后续日期复查，供应商均未返回这只股票的市值",
}
FINANCIAL_CHECKS = {
    "previously_observed_versions_absent": "本轮未返回此前观察到的财报版本",
    "previously_observed_disclosures_absent": "本轮未返回此前观察到的披露记录",
    "reported_version_keys_disagree": "财报金额与版本记录不一致",
    "previously_observed_version_withdrawn_on_recheck": "再次核对仍缺少此前已收到的财报版本",
    "amount_changed_without_version_evidence": "同一财报版本的金额发生变化，缺少对应的更正依据",
}
VERIFIED_STATES = {
    "verified_parent_ttm": "已核验归母净利润 TTM",
    "verified_parent_ttm_csmar_annual_date": "已核验归母净利润 TTM，年报披露日由国泰安核对",
    "verified_ordinary_book": "已核验普通股账面权益",
    "same_edition_csmar_ordinary_book": "国泰安同版财报已核验普通股账面权益",
}
FINANCIAL_REASONS = {
    "component_missing_or_revised": "归母净利润 TTM 所需分项缺失或有修订",
    "disclosure_clock_or_age": "缺少符合披露时间和报告时效的财报",
    "ordinary_book_version_unverified": "普通股账面权益版本待核",
    "source_check_pending": "财务披露或财报版本来源待核",
    "amount_changed_without_version_evidence": "同一财报版本的金额发生变化，缺少对应的更正依据",
}


def field_status(row, field):
    if pd.notna(row[field]):
        return VERIFIED_STATES.get(row.get(field + "_state"), "有值")
    if field in ("volume_shares", "amount_cny") and pd.notna(row.get("quantity_anomaly")) and row["quantity_anomaly"]:
        return "成交量额与当日价格范围或零量口径不符"
    if field in ("market_cap_cny", "ep", "bp"):
        reasons = []
        if pd.isna(row["market_cap_cny"]):
            reasons.append(CAP_REASONS.get(row.get("market_cap_reason"), "缺少供应商日市值"))
        if field in ("ep", "bp"):
            financial = FINANCIAL_REASONS.get(row.get(field + "_state"))
            if pd.notna(row.get("finance_checked")) and not row["finance_checked"]:
                code = str(row.get("finance_check_reason", ""))
                source = FINANCIAL_CHECKS.get(code, financial or "该证券尚未完成财务披露核对")
                for prefix, label in (("get_fina_reports_", "财报版本来源待核"),
                                      ("get_stock_disclosure_date_", "披露日期来源待核"),
                                      ("report_amounts_", "财报金额来源待核")):
                    if code.startswith(prefix):
                        source = label
                        break
                reasons.append(source)
            elif financial:
                reasons.append(financial)
        if reasons:
            return "；".join(reasons)
    if pd.notna(row.get("is_suspended")) and row["is_suspended"]:
        return "当日已登记停牌，字段缺失"
    return "该字段缺失，详因未记录"


def formatted_value(value, field):
    if pd.isna(value):
        return "—"
    if field in ("ep", "bp"):
        return f"{value:.3%}"
    if field == "volume_shares":
        return f"{value:,.0f}"
    if field in ("is_st", "is_suspended"):
        return "是" if value else "否"
    if field == "trade_status_native":
        return {"0": "正常", "1": "停牌"}.get(str(value), str(value))
    if field in ("open_post", "close_post"):
        return f"{value:,.4f}"
    return f"{value:,.2f}"


def security_detail(rows, day):
    section("证券与字段", day)
    left, right = st.columns([1, 1])
    fields = [key for key in FIELDS if key in rows]
    default = next((i for i, key in enumerate(fields) if rows[key].isna().any()), 0)
    field = left.selectbox("查看字段", fields, index=default, format_func=FIELDS.get, key="closing_field")
    scope = right.radio("证券范围", ["缺失证券", "全部证券"], horizontal=True, key="closing_scope")
    query = st.text_input("查找证券代码", placeholder="例如 600000.SH，支持代码前缀",
                          max_chars=16, key="closing_search").strip().upper()
    missing = rows[field].isna()
    subset = rows[missing] if scope == "缺失证券" else rows
    if query:
        subset = subset[subset.stock_code.str.startswith(query)]
    st.caption(f"{day} · {FIELDS[field]}缺失 {int(missing.sum()):,} / {len(rows):,} 只"
               f"　·　当前匹配 {len(subset):,} 只，最多显示 100 只")
    if subset.empty:
        st.info("当日该字段全部有值。" if scope == "缺失证券" and not missing.any()
                else "当前范围没有匹配的证券。")
        return
    data = [{"stock": row["stock_code"], "value": formatted_value(row[field], field),
             "reason": field_status(row, field)}
            for row in subset.sort_values("stock_code").head(100).to_dict("records")]
    grid_table(data, [("stock", "证券代码"), ("value", FIELDS[field]), ("reason", "字段状态")])


def _historical_day(settings, day):
    from quant_core.data_api import read_pinned_parquet
    from quant_core.market_factor_store import current_market
    from quant_core.published_experiments import PublicationReader

    _, market = current_market(settings)
    month = (market or {}).get("months", {}).get(day[:7])
    if not month or day not in month["calendar"]:
        st.info(f"{day} 在历史日线与每日更新中均无已发布明细。")
        return
    ref = month["data"]
    source = PublicationReader(settings).file(ref)
    fields = ("trade_date", "stock_code", "close", "open", "high", "low", "volume_shares",
              "amount_cny", "open_post", "close_post", "trade_status_native", "is_st", "is_suspended")
    frame = read_pinned_parquet(source, columns=fields)
    rows = frame.loc[pd.to_datetime(frame.trade_date).eq(pd.Timestamp(day))]
    if rows.empty:
        st.warning(f"{day} 列在月度交易日历中，归档内没有该日证券明细。")
        return
    if rows.stock_code.isna().any() or rows.stock_code.duplicated().any():
        raise ValueError("历史日线同日证券代码缺失或重复")
    section(f"{day} · 日线字段覆盖", "历史月度归档")
    st.caption(f"归档有 {len(rows):,} 条证券记录 · 月份 {day[:7]} · 版本 {ref['sha256']}")
    security_detail(rows, day)


def closing_quality(settings, *, selected_day=None):
    from quant_core.closing_update import latest, load_day

    section("日线")
    try:
        release = latest(settings)
        if selected_day is not None and (not release or selected_day not in release["dates"]):
            _historical_day(settings, selected_day)
            return
        if not release:
            st.info("尚无已发布的逐日收盘数据。已发布的整月因子版本可在「因子研究 → 行情因子与公式」折叠参考中查看。")
            return
        summary = {row["trade_date"]: row for row in release["summary"]}
        dates = sorted(release["dates"], reverse=True)
        if not dates or set(dates) != set(summary):
            raise ValueError("逐日清单与交易日不一致")
        target = f"　·　目标截止 {release['as_of']}" if release['as_of'] != dates[0] else ""
        if selected_day is None:
            st.markdown(f"**数据截至 {dates[0]}**　·　已发布 {len(dates)} 个交易日{target}")
        def complete_days(*keys):
            return sum(row["securities"] > 0 and all(row[key] == row["securities"] for key in keys)
                       for row in summary.values())
        st.caption(f"开高低收及成交量额齐全 {complete_days('price_complete', 'volume_amount_complete')} 日"
                   f"　·　供应商日市值齐全 {complete_days('cap_complete')} 日"
                   f"　·　EP 或 BP 有缺失 {len(dates) - complete_days('ep_complete', 'bp_complete')} 日")
        with st.expander("逐日覆盖与发布口径"):
            stamp = pd.Timestamp(release["published_at"]).tz_convert("Asia/Shanghai")
            st.caption(f"逐日增量版本发布于北京时间 {stamp:%Y-%m-%d %H:%M}。整月因子和收益标签另见「因子研究 → 行情因子与公式」。"
                       "当日沪深普通 A 股范围取交易名单与停牌名单的并集。")
            if release.get("release"):
                st.caption("收盘数据版本 SHA-256 · " + release["release"]["sha256"])
            daily = [dict(day=day, total=count(summary[day]["securities"]),
                          **{key: count(summary[day][key]) for key in COVERAGE}) for day in dates]
            grid_table(daily, [("day", "交易日"), ("total", "证券数"), *COVERAGE.items()])
        day = selected_day or st.selectbox("收盘交易日", dates, key="closing_day")
        row = summary[day]
        total = row["securities"]
        section(f"{day} · 字段覆盖", f"当日沪深 A 股 {total:,} 只，含停牌证券")
        facts([(label, f"{row[key]:,} / {total:,}") for key, label in COVERAGE.items()])
        if row.get("retry_pending"):
            st.warning("该日有数据源待重试，当前展示本次已核对的记录。")
        gaps = [f"{FIELDS[key]} {n:,} 只" for key, n in row.get("missing_counts", {}).items() if n and key in FIELDS]
        if gaps:
            st.caption("当日缺失 · " + "，".join(gaps))
        rows = load_day(settings, day, release=release)
        row_dates = pd.to_datetime(rows["trade_date"]).dt.strftime("%Y-%m-%d")
        if len(rows) != total or rows["stock_code"].duplicated().any() or not row_dates.eq(day).all():
            raise ValueError("证券明细与发布日汇总不一致")
        security_detail(rows, day)
    except SOURCE_ERRORS as exc:
        st.warning("收盘数据来源待核 · " + source_issue(exc))
