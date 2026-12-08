"""按交易日查看登记覆盖，再按当天名单核验个股。"""

from datetime import date, datetime, timedelta, timezone

import streamlit as st

from quant_core.workbench_calendar_coverage import calendar_coverage
from quant_core.workbench_stock_coverage import audit_stock_day
from ui.report_layout import count, esc, facts, heading, section
from ui.report_sources import SOURCE_ERRORS, source_issue


_MATRIX_STYLE = """
<style>
.st-key-cov_grid [data-testid="stHorizontalBlock"] {
  display:grid!important; grid-template-columns:minmax(48px,.88fr) repeat(6,minmax(0,1fr));
  align-items:center; gap:5px;
}
.st-key-cov_grid [data-testid="stColumn"] {width:100%!important;min-width:0!important;}
.st-key-cov_grid [data-testid="stVerticalBlock"] {gap:5px;}
.st-key-cov_grid .cov-month {text-align:center;color:var(--desk-secondary);font-size:.78rem;}
.st-key-cov_grid [class*="st-key-cov_profile_"] button {
  text-align:left;justify-content:flex-start;background:transparent;color:var(--desk-ink);
  border-color:transparent;padding-left:4px;
}
.st-key-cov_grid [class*="st-key-cov_profile_"] button:hover {border-color:var(--desk-green);}
.st-key-cov_grid button {width:100%;min-height:50px;padding:3px 2px;border-radius:4px;}
.st-key-cov_grid button p {font:600 .74rem/1.35 var(--desk-body);font-variant-numeric:tabular-nums;}
.st-key-cov_grid button :is([data-testid="stMarkdownContainer"],p) {
  white-space:normal!important;overflow:visible!important;text-overflow:clip!important;word-break:normal;
}
.st-key-cov_grid [class*="st-key-cov_cell_complete_"] button {
  background:var(--desk-wash);color:var(--desk-green);border-color:var(--desk-wash);
}
.st-key-cov_grid :is([class*="st-key-cov_cell_partial_"],[class*="st-key-cov_cell_missing_"]) button {
  background:var(--desk-amber-wash);color:var(--desk-amber);border-color:var(--desk-amber-wash);
}
.st-key-cov_grid :is([class*="st-key-cov_cell_outside_"],[class*="st-key-cov_cell_pending_"],
  [class*="st-key-cov_cell_unverified_"]) button {background:var(--desk-inset);color:var(--desk-muted);border-color:var(--desk-rule);}
.st-key-cov_grid button[kind="primary"] {outline:2px solid var(--desk-green);outline-offset:0;}
.st-key-cov_grid button:focus-visible {outline:3px solid var(--desk-focus);outline-offset:2px;}
.cov-profile-facts {display:grid;margin:.25rem 0;}
.cov-profile-facts div {display:flex;align-items:baseline;justify-content:space-between;gap:12px;
  padding:7px 0;border-top:1px solid var(--desk-rule);}
.cov-profile-facts dt {color:var(--desk-secondary);font-size:.85rem;}
.cov-profile-facts dd {margin:0;text-align:right;color:var(--desk-ink);font-weight:650;
  font-variant-numeric:tabular-nums;overflow-wrap:anywhere;}
.st-key-cov_side .study-facts {grid-template-columns:repeat(2,minmax(0,1fr));}
.st-key-cov_side {border-left:1px solid var(--desk-rule);padding-left:clamp(12px,1.6vw,24px);}
.st-key-cov_side [data-testid="stPills"] button {min-height:25px;padding:1px 7px;}
.st-key-cov_side [data-testid="stPills"] button p {font-size:.76rem;}
@media(max-width:680px) {
  .st-key-cov_grid [data-testid="stHorizontalBlock"] {gap:3px;grid-template-columns:51px repeat(6,minmax(0,1fr));}
  .st-key-cov_grid button {height:74px;}
  .st-key-cov_grid button p {font-size:.66rem;}
  .st-key-cov_grid [class*="st-key-cov_profile_"] button {padding-left:0;}
  .st-key-cov_side {border-left:0;border-top:1px solid var(--desk-rule);padding:12px 0 0;}
}
</style>
"""


def _month_label(record):
    if record["status"] in ("partial", "missing"):
        return f"缺 {len(record['missing_dates'])} 天"
    return {
        "complete": "交易日已到齐", "outside": "范围外",
        "pending": "未到时点", "unverified": "覆盖待核",
    }[record["status"]]


def _set_focus(domain, month, mode="day"):
    st.session_state["cov_focus"] = (domain, month)
    st.session_state["cov_mode"] = mode
    _close_detail()


def _close_detail():
    st.session_state.pop("cov_detail_context", None)


def _toggle_detail(domain, day):
    wanted = {"domain": domain, "day": day}
    if st.session_state.get("cov_detail_context") == wanted:
        _close_detail()
    else:
        st.session_state["cov_detail_context"] = wanted


def _detail_button(domain, day, label):
    opened = st.session_state.get("cov_detail_context") == {"domain": domain, "day": day}
    st.button("收起数据明细" if opened else label, key=f"cov_detail_{domain}_{day or 'all'}",
              on_click=_toggle_detail, args=(domain, day))


def _dataset_overview(settings, domain):
    from quant_core.workbench_dataset_overviews import dataset_overview

    return dataset_overview(settings, domain)


def _render_detail(settings, domain, day):
    from ui.data_domain_details import render_domain_detail

    render_domain_detail(settings, domain, day)


@st.dialog("字段字典", width="large")
def _field_dictionary(domain=None):
    from ui.warehouse_health import render_field_dictionary

    render_field_dictionary(domain)


def _initial_day_link(today):
    if st.session_state.get("_cov_link_checked"):
        return
    st.session_state["_cov_link_checked"] = True
    domain = st.query_params.get("coverage_domain")
    raw_day = st.query_params.get("coverage_day")
    if not raw_day and st.query_params.get("view") == "overview":
        if domain == "finance":
            st.session_state["cov_finance_open"] = True
        elif domain in ("daily", "opening_auction", "minute_bars", "lhb"):
            _set_focus(domain, today.month, "profile")
        return
    if domain not in ("daily", "opening_auction", "minute_bars", "lhb") or not raw_day:
        return
    try:
        day = date.fromisoformat(raw_day)
    except ValueError:
        return
    if day.isoformat() != raw_day or day.year < 2012 or day > today:
        return
    return domain, day


def _apply_day_link(settings, domain, day):
    try:
        data = calendar_coverage(settings, day.year)
    except SOURCE_ERRORS:
        return
    cell = data["months"][domain][day.month - 1]
    iso_day = day.isoformat()
    if cell["status"] in ("outside", "unverified") or iso_day not in cell["calendar_dates"]:
        return
    if iso_day in cell["future_dates"] or iso_day in cell["pending_dates"]:
        return
    st.session_state.update({
        "cov_year": day.year, "cov_half": "上半年" if day.month <= 6 else "下半年",
        "cov_focus": (domain, day.month), "cov_mode": "day",
        f"cov_day_{domain}_{day.year}_{day.month}": iso_day,
    })
    if st.query_params.get("coverage_audit") == "1":
        st.session_state[f"cov_audit_{domain}_{iso_day}"] = True


def _render_matrix(calendar, year, first_month, focus, mode):
    months = range(first_month, first_month + 6)
    with st.container(key="cov_grid"):
        headers = st.columns(7)
        headers[0].html('<div class="cov-month">数据域</div>')
        for column, month in zip(headers[1:], months):
            column.html(f'<div class="cov-month">{month} 月</div>')
        for domain, label in calendar["domains"].items():
            columns = st.columns(7)
            showing_profile = mode == "profile" and focus[0] == domain
            columns[0].button(
                f"{label}  \n总览 ↗", key=f"cov_profile_{domain}", width="stretch",
                type="primary" if showing_profile else "secondary",
                on_click=_set_focus, args=(domain, focus[1], "day" if showing_profile else "profile"),
            )
            for column, month in zip(columns[1:], months):
                cell = calendar["months"][domain][month - 1]
                state = cell["status"]
                title = _month_label(cell)
                comparable = state not in ("outside", "unverified") and cell["expected"] is not None
                ratio = f"{cell['received']}/{cell['expected']}" if comparable else "—"
                column.button(
                    f"{title}  \n{ratio}", key=f"cov_cell_{state}_{year}_{domain}_{month}",
                    type="primary" if mode == "day" and focus == (domain, month) else "secondary",
                    width="stretch", on_click=_set_focus, args=(domain, month),
                )


def _render_profile(settings, domain, label, month=None):
    issue = None
    try:
        with st.spinner(f"读取{label}全期统计"):
            profile = _dataset_overview(settings, domain)
    except SOURCE_ERRORS as exc:
        profile, issue = None, source_issue(exc)
    if domain != "finance":
        section(f"{label}总览", "全期")
    if issue:
        st.warning("总览来源待核 · " + issue)
    elif profile:
        st.write(profile["scope"])
        rows = "".join(
            f'<div><dt>{esc(item["label"])}</dt><dd>{esc(item["value"])}</dd></div>'
            for item in profile["facts"]
        )
        if rows:
            st.html(f'<dl class="cov-profile-facts">{rows}</dl>')
        if profile["note"]:
            st.caption(profile["note"])
        if profile["source"]:
            st.caption(f"依据 · {profile['source']}")
    else:
        st.caption("暂没有可核验的全期统计。")
    with st.container(horizontal=True):
        if month is not None:
            st.button(f"查看 {month} 月交易日", key=f"cov_back_{domain}",
                      on_click=_set_focus, args=(domain, month))
        if st.button(f"查{label}字段", key=f"cov_fields_{domain}"):
            _field_dictionary(domain)
        _detail_button(domain, None, "查看财务数据明细" if domain == "finance" else "查看数据明细")


def _date_status(day, record):
    if record["status"] == "unverified":
        return "待核"
    for key, label in (
        ("received_dates", "已登记"), ("pending_dates", "待更新"),
        ("future_dates", "未到"), ("missing_dates", "缺记录"),
    ):
        if day in record[key]:
            return label
    return "待核"


def _render_audit(settings, domain, day):
    """Show quote coverage and any financial checks bound to the same daily release."""
    try:
        result = audit_stock_day(settings, domain, day)
    except SOURCE_ERRORS as exc:
        st.warning("逐股核验暂时不可用 · " + source_issue(exc))
        return
    outcome = {
        "complete": "应有股票已逐只核对",
        "incomplete": "当日逐股核验有缺口",
        "unverified": "逐股完整性待核",
        "not_applicable": "该数据域另有核验口径",
    }[result["status"]]
    if result["status"] == "complete":
        st.success(outcome)
    elif result["status"] == "not_applicable":
        st.info(outcome)
    else:
        st.warning(outcome)
    if result["expected"] is not None:
        facts([
            ("当日应有股票", count(result["expected"])), ("有合格行情", count(result["accepted"])),
            ("确认停牌", count(result["suspended"])), ("待核股票", count(result["pending"])),
        ])
    if result["note"]:
        st.write(result["note"])
    finance = result.get("finance")
    if finance:
        if finance["status"] == "complete":
            st.caption(f"财务估值已逐只核对 {count(finance['checked'])}/{count(finance['expected'])} 只，含已查明原因的空值。")
        else:
            reasons = [finance["reason"]] if finance["reason"] else []
            if finance["pending"] is not None:
                reasons.append(f"应有名单待核 {count(finance['pending'])} 只，名单外 {count(finance['unexpected'])} 只")
            if finance["examples"]:
                reasons.append("涉及代码（最多 10 只） " + "、".join(finance["examples"]))
            st.warning("财务估值尚未通过盘后验收。" + "。".join(reasons))
    if result["raw_missing"] is not None:
        st.caption(f"应返回的原始记录缺失 {count(result['raw_missing'])} 条，单列提示。")
    if result["source"]:
        st.caption(f"核验依据 · {result['source']}")
    if result["details"]:
        columns = ["stock_code", "status", "reason"]
        if any(row.get("evidence") for row in result["details"]):
            columns.append("evidence")
        st.dataframe(
            result["details"], column_order=columns, column_config={
                "stock_code": "股票代码", "status": "核验状态", "reason": "原因", "evidence": "核验依据",
            },
            hide_index=True, width="stretch",
        )


def _render_month(settings, calendar, year, domain, month):
    record = calendar["months"][domain][month - 1]
    label = calendar["domains"][domain]
    section("交易日明细", f"{label} · {year} 年 {month} 月")
    if domain == "daily":
        st.caption("日线按历史归档与每日增量的实际交易日合并去重。")
    if record["status"] == "outside":
        st.caption("本月在该数据域采集范围之外。")
        return
    dates = record["calendar_dates"]
    if record["status"] == "unverified":
        st.warning("本月缺少可靠的日历或发布证据，暂不能判定缺几天。")
    else:
        st.write(f"全月 {len(dates)} 个交易日，已到更新时点 {count(record['expected'])} 天，"
                 f"其中已登记 {count(record['received'])} 天。")
        if record["missing_dates"]:
            st.caption("缺少日期 · " + "、".join(record["missing_dates"]))
        if record["pending_dates"]:
            st.caption("待更新 · " + "、".join(record["pending_dates"]))
    if not dates:
        return
    preferred = record["missing_dates"] or record["received_dates"] or record["pending_dates"]
    day_key = f"cov_day_{domain}_{year}_{month}"
    first_day = max(preferred) if preferred else min(dates)
    saved_day = st.session_state.get("cov_last_day", {}).get(day_key)
    if saved_day in dates:
        first_day = saved_day
    day = st.pills(
        "选择交易日查看股票", sorted(dates), required=True,
        default=None if day_key in st.session_state else first_day,
        format_func=lambda value: f"{value[-2:]} · {_date_status(value, record)}",
        key=day_key, width="stretch", on_change=_close_detail,
    )
    if day is None:
        return
    st.session_state.setdefault("cov_last_day", {})[day_key] = day
    if day in record["future_dates"] or day in record["pending_dates"]:
        st.caption("所选交易日尚未到更新时点。")
        return
    if st.toggle(f"查看 {day} 的逐股核验", key=f"cov_audit_{domain}_{day}"):
        _render_audit(settings, domain, day)
    _detail_button(domain, day, "查看当日数据明细")
    return day


def _toggle_finance():
    st.session_state["cov_finance_open"] = not st.session_state.get("cov_finance_open", False)
    if not st.session_state["cov_finance_open"] and st.session_state.get("cov_detail_context", {}).get("domain") == "finance":
        _close_detail()


@st.fragment
def render_research_coverage(settings):
    """展示月份登记情况；逐股核验仅在用户选择时读取当天证据。"""
    now = datetime.now(timezone(timedelta(hours=8)))
    link = _initial_day_link(now.date())
    if link:
        _apply_day_link(settings, *link)
    st.html(_MATRIX_STYLE)
    title, tools = st.columns([4, 1], vertical_alignment="center")
    with title:
        heading("研究数据总览", "沪深普通 A 股 · 交易日覆盖与逐股核验")
    if tools.button("查字段", key="cov_fields_all", icon=":material/search:"):
        _field_dictionary()

    left, right = st.columns([3, 2], gap="medium")
    active_detail = None
    with left:
        section("交易日覆盖")
        controls = st.columns([1, 1])
        year = controls[0].selectbox("年份", range(now.year, 2011, -1), key="cov_year", on_change=_close_detail)
        half_index = None if "cov_half" in st.session_state else int(now.month > 6)
        half = controls[1].radio(
            "期间", ("上半年", "下半年"), index=half_index, horizontal=True, key="cov_half", on_change=_close_detail,
        )
        first_month = 1 if half == "上半年" else 7
        try:
            calendar = calendar_coverage(settings, year)
        except SOURCE_ERRORS as exc:
            st.warning("交易日覆盖暂时不可用 · " + source_issue(exc))
            calendar = None
        if calendar is not None:
            st.caption("点数据名称看全期总览，点月份看交易日。每格显示已登记 / 应有交易日数。")
            domain, month = st.session_state.get("cov_focus", ("daily", now.month))
            if not first_month <= month < first_month + 6:
                month = first_month + (month - 1) % 6
            mode = st.session_state.get("cov_mode", "day")
            _render_matrix(calendar, year, first_month, (domain, month), mode)
            st.caption("当天有发布记录即计入已登记。逐只股票是否齐全，可在所选交易日核验。")
            st.caption(f"比较截至 {calendar['as_of']} · 北京时间 20:30 起，当日尚无发布记录计为缺日。"
                       f" · {calendar['calendar_source']}")
            for issue in calendar["issues"]:
                st.caption(str(issue))
    with right:
        with st.container(key="cov_side"):
            if calendar is None:
                st.caption("请在交易日覆盖可用时选择数据域或月份。")
            elif mode == "profile":
                with st.container(key=f"cov_profile_panel_{domain}"):
                    _render_profile(settings, domain, calendar["domains"][domain], month)
                active_detail = {"domain": domain, "day": None}
            else:
                day = _render_month(settings, calendar, year, domain, month)
                if day is not None:
                    active_detail = {"domain": domain, "day": day}

    if active_detail and active_detail == st.session_state.get("cov_detail_context"):
        with st.container(border=True):
            _render_detail(settings, **active_detail)

    st.divider()
    with st.container(key="cov_ths_indices"):
        label, action = st.columns([3, 1], vertical_alignment="center")
        with label:
            section("同花顺板块与指数")
            st.caption("指数涨跌、涨停家数与成分股名单")
        if action.button("查看指数榜单", key="ths_indices_open", icon=":material/leaderboard:"):
            st.query_params.from_dict({"page": "数据与运维", "view": "ths-indices"})
            st.rerun(scope="app")

    st.divider()
    label, action = st.columns([3, 1], vertical_alignment="center")
    with label:
        section("财务与估值")
        st.caption("报告期、公告披露时间与财务版本")
    finance_open = st.session_state.get("cov_finance_open", False)
    action.button("收起总览" if finance_open else "查看总览", key="cov_finance_overview",
                  on_click=_toggle_finance)
    if finance_open:
        with st.container(key="cov_profile_panel_finance", border=True):
            _render_profile(settings, "finance", "财务与估值")
            if st.session_state.get("cov_detail_context") == {"domain": "finance", "day": None}:
                _render_detail(settings, "finance", None)
