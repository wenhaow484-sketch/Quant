"""Published historical market coverage and security-day drilldown."""

import streamlit as st
from ui.stock_notes import stock_frame

from quant_core.lab_store import LabStore
from quant_core.market_factor_store import current_market
from quant_core.market_formula_store import formula_catalog
from quant_core.infra.publication import PublicationReader
from quant_core.workbench.market import MARKET_FACTORS, REASON_LABELS, MarketFactorView, release_refs
from ui.report_layout import component, count, grid_table, pct, section, statistics
from quant_core.workbench.reports import SOURCE_ERRORS, source_issue
from ui.view_state import saved, select, user_change


FOLLOW_LATEST = "latest"


@st.fragment(run_every="20s")
def watch_market_quality(settings, view=None, progress=None):
    """Only rerender the open dashboard when its published inputs advance."""
    try:
        reference, _ = current_market(settings)
        if reference != (view.reference if view else None):
            st.rerun()
        if view and (view.update_pending_cores() != progress
                     or formula_catalog(settings, reference) != view.formulas):
            st.rerun()
    except SOURCE_ERRORS as exc:
        st.warning("行情覆盖自动更新待核 · " + source_issue(exc))


def selected_market(settings, page, *, controls=None, initial=None):
    reference, manifest = current_market(settings)
    if not reference:
        st.info("历史行情因子尚无已发布版本。")
        if page == "quality":
            watch_market_quality(settings)
        return None
    refs = release_refs(settings, reference)
    latest = reference["sha256"]
    if page == "quality":
        labels = {FOLLOW_LATEST: "自动跟随最新发布", **{key: "固定版本 · " + key[:12] for key in refs}}
    else:
        labels = {key: ("最新已发布 · " if key == latest else "历史版本 · ") + key[:12] for key in refs}
    host = controls if controls is not None else st
    if initial and initial not in labels:
        host.warning("上次预览的行情版本已不可用，请重新选择版本。")
    index = list(labels).index(initial) if initial in labels else (None if initial else 0)
    selection = host.selectbox("行情数据版本", labels, index=index, format_func=labels.get, key=page + "_market_release")
    if selection is None:
        return None
    version = latest if selection == FOLLOW_LATEST else selection
    if version != latest:
        reference = refs[version]
        manifest = PublicationReader(settings).json(reference)
    provenance = host if controls is not None else st.expander("行情版本凭据")
    provenance.caption("行情发布 SHA-256 · " + reference["sha256"])
    view = MarketFactorView(settings, reference, manifest, formula_catalog(settings, reference))
    if selection == FOLLOW_LATEST:
        progress = None
        try:
            previous = set(view.cores)
            progress = view.update_pending_cores()
            if view.cores - previous:
                provenance.caption("待发布月份的 Core 验收进度 SHA-256 · " + progress["sha256"])
        except SOURCE_ERRORS as exc:
            st.warning("最新 Core 进度待核 · " + source_issue(exc))
        watch_market_quality(settings, view, progress)
    return view


def why_text(reasons):
    return "，".join(f"{REASON_LABELS.get(key, key)} {amount:,}"
                    for key, amount in sorted(reasons.items(), key=lambda item: -item[1]) if amount)


def show_momentum_seam(view, month):
    from quant_core.market_month_comparison import load_comparison, warmup_comparison
    from quant_core.market_seam_audit import load_audit

    proof = view.seam(month)
    if proof:
        st.write(f"{proof['left']} → {month} 复权接缝已核验 · {proof['batches']:,} 批独立报价，"
                 f"{proof['symbols']:,} 只证券，双月共 {proof['keys']:,} 个证券日。")
        st.caption('接缝证明 SHA-256 · '+proof['reference']['sha256'])
    audit = (warmup_comparison(view.reader,view.reference,view.manifest,month)
             or load_audit(view.reader.settings,view.reference,month)
             or load_comparison(view.reader,view.parts[month]))
    if not audit:
        return
    ref, stats = audit
    st.write(f"同一候选池的 20 日动量有效数从 {stats['before']:,} 个变为 {stats['after']:,} 个。"
             f"新增 {stats['added']:,} 个，退出 {stats['lost']:,} 个，已有有效值变化 {stats['changed']:,} 个。")
    st.caption("对照行情版本 "+stats['baseline']['sha256']+" · 逐键核对 SHA-256 "+ref['sha256'])


def show_return_window(view, month):
    from quant_core.market_factor_diagnostics import label_sources

    sources = view.manifest.get('sources',{})
    if month >= '2021-01' or not sources.get('early_plan'):
        return
    label = label_sources(view.reader,[month],sources).get(month)
    if not label:
        st.caption("5、10、20 日报价收益标签待验收。")
        return
    part = view.parts[month]
    if any(label[k]!=part['source'][k] for k in ('open_selection','base_core')):
        raise ValueError('报价标签与所选行情月份来源不一致')
    selection = view.reader.json(label['release'])
    quality = view.reader.json(selection['quality'])
    stats = quality['horizon_statistics']
    if quality['rows']!=part['rows']:
        raise ValueError('报价标签与行情证券日分母不一致')
    st.write("池内有效报价收益标签 · "+"，".join(
        f"{h} 日 {stats[str(h)]['entry_eligible_valid']:,} 个" for h in (5,10,20)))
    st.caption("从信号后首个交易日开盘算至持有期末开盘。标签发布 SHA-256 · "+label['release']['sha256'])


def show_drill(view, key, month, selection):
    section(f"{view.names[key]} · {month}", "逐交易日覆盖")
    pending = view.pending(key, month)
    if pending:
        st.info(pending)
        return
    part = view.parts[month]
    cell = view.cell(key, month)
    statistics([("全部证券日", count(part["rows"])), ("当日可入池证券日", count(part["eligible"])),
                ("池内因子有效数", count(cell["ok"])),
                ("池内覆盖率", pct(cell["ok"] / part["eligible"] if part["eligible"] else None))])
    if cell["why"]:
        st.caption("池内缺失原因 · " + why_text(cell["why"]))
    days = view.days(key, month)
    grid_table([dict(date=row["date"], eligible=count(row["eligible"]), valid=count(row["ok"]),
                     coverage=pct(row["ok"] / row["eligible"] if row["eligible"] else None),
                     missing=why_text(row["why"]) or "—") for row in days],
               [("date", "交易日"), ("eligible", "可入池"), ("valid", "因子有效"),
                ("coverage", "池内覆盖率"), ("missing", "缺失原因及数量")])
    if key == 'mom_20':
        with st.expander('月份来源与核验'):
            show_momentum_seam(view, month)
            show_return_window(view, month)
    if not days:
        return
    section("证券日明细")
    scope = f"market_detail_{selection}_{key}_{month}"
    date_col, code_col = st.columns(2)
    day = date_col.selectbox("行情交易日", [row["date"] for row in days], key=scope + "_day")
    query = code_col.text_input("证券代码或身份", max_chars=64, placeholder="输入代码前缀", key=scope + "_query")
    missing = st.checkbox("仅显示池内因子缺失的证券", key=scope + "_missing")
    rows = view.securities(key, month, day, query.strip(), missing)
    if rows.empty:
        st.info("该日期和筛选条件下没有证券记录。")
        return
    if not {"stock_code", "security_id", "entry_candidate", "factor_value", "factor_status", "rank_percentile",
            "open", "high", "low", "close", "open_post", "close_post", "amount_cny", "volume_shares"} <= set(rows):
        raise ValueError("已发布证券日明细缺少行情或因子字段")
    columns = {"stock_code": "证券代码", "security_id": "证券身份", "entry_candidate": "当日可入池",
               "factor_value": "因子值", "mean_rank": "池内升序名次", "rank_denominator": "排名分母",
               "rank_percentile": "池内百分位", "factor_status": "计算状态", "close_post": "后复权收盘",
               "open_post": "后复权开盘", "open": "开盘", "high": "最高", "low": "最低", "close": "收盘",
               "volume_shares": "成交量（股）", "amount_cny": "成交额（元）",
               "is_st": "当日 ST", "is_suspended": "停牌", "trade_status_native": "原生交易状态",
               "identity_warning": "证券身份待核", "units_verified": "量额单位已核验", "post_chain": "复权链",
               "feature_available_at": "因子可得时点", "earliest_decision_at": "最早决策时点"}
    table = rows[[key for key in columns if key in rows]].rename(columns=columns)
    table["计算状态"] = table["计算状态"].map(lambda value: REASON_LABELS.get(value, value))
    st.dataframe(stock_frame(table), hide_index=True, width="stretch")
    st.caption(f"按代码和证券身份排序，最多显示 100 行 · 行情分区 SHA-256 {part['data']['sha256']}")
    if key in view.formulas:
        st.caption("公式分区 SHA-256 · " + view.formula_part(key, month)["data"]["sha256"])


def visible_months(store, scope, periods):
    years = sorted({m[:4] for m in periods}, reverse=True)
    if not years:
        return []
    previous = saved(store, scope).get("cell") or {}
    last_year = str(previous.get("month", ""))[:4]
    year = select(store, scope, "year", "时间轴年份", [*years, "全部年份"],
                  default=last_year if last_year in years else years[0],
                  labeler=lambda value: "全部历史" if value == "全部年份" else value)
    return [m for m in periods if year == "全部年份" or m.startswith(year)]


def market_quality(settings):
    overview = st.container()
    sources = st.expander("版本与口径")
    view = selected_market(settings, "quality", controls=sources)
    if view is None:
        return
    periods = view.months
    store = LabStore(settings)
    selection = st.session_state.quality_market_release
    scope = "quality/market/" + selection
    with overview:
        section("行情因子覆盖时间轴", f"{periods[0]} 至 {periods[-1]}")
        mode = '跟随最新发布' if selection == FOLLOW_LATEST else '固定版本'
        missing_core, waiting = len(periods) - len(view.cores), len(view.cores) - len(view.parts)
        st.markdown(f"**月份发布进度 {len(view.parts)} / {len(periods)}**　·　底表待验收 {missing_core} 个月"
                    f"　·　因子待发布 {waiting} 个月　·　{mode} {view.reference['sha256'][:8]}")
    sources.caption(f"已发布月份共 {sum(p['rows'] for p in view.parts.values()):,} 个证券日，"
                    f"其中当日可入池 {sum(p['eligible'] for p in view.parts.values()):,} 个证券日。"
                    f"矩阵内 {len(view.names)} 项因子均按当月可入池证券日计算覆盖率。")
    selected = saved(store, scope).get("cell")
    months = visible_months(store, scope, periods)
    widget = "market_matrix_" + selection
    if selected and (selected["factor"] not in view.names or selected["month"] and selected["month"] not in months):
        selected = None

    def choose():
        cell = st.session_state[widget].cell
        if (isinstance(cell, dict) and cell.get("factor") in view.names
                and "month" in cell and (cell["month"] is None or cell["month"] in months)):
            user_change(store, scope, cell={"month": cell["month"], "factor": cell["factor"]})

    component("timeline")(data=view.timeline(months, selected), key=widget, on_cell_change=choose)
    if selected and selected["month"]:
        show_drill(view, selected["factor"], selected["month"], selection)


def market_cards(view):
    rows = []
    for key, meta in MARKET_FACTORS.items():
        eligible = sum(part["eligible"] for part in view.parts.values())
        valid = sum(view.cell(key, month)["ok"] for month in view.parts)
        rows.append({"name": meta.name, "formula": meta.formula, "unit": meta.unit, "valid": count(valid),
                     "rate": pct(valid / eligible if eligible else None)})
    grid_table(rows, [("name", "因子"), ("formula", "计算公式"), ("unit", "单位"),
                      ("valid", "池内有效证券日"), ("rate", "池内覆盖率")])
