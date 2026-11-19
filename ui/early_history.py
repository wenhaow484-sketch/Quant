"""Show immutable monthly observations, dated price labels and their permitted uses."""

from collections import Counter
import json

import pandas as pd
import streamlit as st

from quant_core.config import PROJECT_ROOT
from ui.early_quote_review import show_review


STAGES = ["2018–2020", "2015–2017", "2012–2014", "2021 接缝种子"]


BAND_STATES = {
    "matches_standard_formula": "符合常规公式",
    "outside_standard_formula": "偏离常规公式",
    "missing_or_zero_band": "涨跌停报价缺失或为零",
    "suspended": "已停牌",
    "state_or_exception_unresolved": "状态或例外待证",
}


def band_rows(months, opened):
    result = []
    for month in months:
        report = opened["monthly"].get(month, {}).get("rules")
        counts = None
        if report is not None:
            counts = Counter()
            for part in report["counts"]:
                if part["state"] not in BAND_STATES or type(part["rows"]) is not int or part["rows"] < 0:
                    raise ValueError("未知的价格规则核对状态或计数")
                counts[part["state"]] += part["rows"]
            if sum(counts.values()) != report["rows"]:
                raise ValueError("价格规则分组数未对回该月原始分母")
        result.append(
            {
                "月份": month,
                **{title: counts[key] if counts is not None else None for key, title in BAND_STATES.items()},
            }
        )
    return pd.DataFrame(result)


def stage_rows(plan, view, stage):
    start = int(stage[:4])
    end = start if start == 2021 else start + 2
    months = sorted(
        t["period"] for t in plan["tasks"] if t["kind"] == "month" and start <= int(t["period"][:4]) <= end
    )
    checkpoints = (view["progress"] or {}).get("months", {})
    outcomes = (view["labels"] or {}).get("months", {})
    rows = []
    for month in months:
        accepted = view["open"]["monthly"].get(month)
        core = checkpoints.get(month)
        window = view["windows"].get(month)
        outcome = outcomes.get(month, {})
        measures = {}
        source = "待验收"
        if outcome.get("state") == "COMPLETED":
            source, measures = "整月发布", outcome["horizons"]
        elif window is not None:
            source, measures = "独立窗口发布", window["statistics"]
        elif outcome.get("state") == "BLOCKED":
            source = "阻断 · " + outcome["reason"]
        open_state = "待验收"
        if accepted:
            open_state = "通过" if accepted["financial_pass"] and accepted["coverage_complete"] else "有缺口"
        row = {
            "月份": month,
            "Core": "已发布" if core is not None or accepted is not None else "待发布",
            "复权开盘核验": open_state,
            "证券日": accepted["security_days"] if accepted else None,
            "已核准复权开盘": accepted["verified_open"] if accepted else None,
            "跨月报价标签": source,
            "正式研究准入": "未准入",
        }
        for n in (5, 10, 20):
            row[f"{n} 日有效报价数"] = measures[str(n)]["valid"] if str(n) in measures else None
        rows.append(row)
    return pd.DataFrame(rows)


def seam_summary(reader, seam, plan_ref, selected_months):
    """Only apply a seam to months carrying its exact Core and adjusted-open selections."""
    periods = [seam["left"], seam["right"]]
    if (
        seam["plan"] != plan_ref
        or seam["research_ready"] is not False
        or pd.Period(periods[0], "M") + 1 != pd.Period(periods[1], "M")
    ):
        raise ValueError("接缝计划、用途或相邻月份不符")
    if any(month not in selected_months for month in periods):
        return None
    opened = reader.json(seam["opened"])
    months = [opened["monthly"][m] for m in periods]
    if [m["base_core"] for m in months] != seam["source_versions"]:
        raise ValueError("接缝登记与其开盘发布的 Core 不一致")
    if any(
        any(selected_months[p][key] != m[key] for key in ("base_core", "open_selection"))
        for p, m in zip(periods, months)
    ):
        return None
    edge = f"{periods[0]} → {periods[1]}"
    if not seam["passed"]:
        return edge + " 接缝未通过 · " + str(seam.get("stopped_reason") or "原因待核")
    close = reader.json(seam["close_bridge"])
    comparison = close["aggregate_comparison"]
    proofs = [reader.json(ref) for ref in seam["open_proofs"]]
    selections = [m["open_selection"] for m in months]
    if (
        not proofs
        or close["plan"] != reader.json(seam["bridge_plan"])
        or close["plan"]["source_versions"] != seam["source_versions"]
        or not close["pass"]
        or not comparison["pass"]
        or [p["probe_reference"] for p in proofs] != close["raw_references"]
        or any(
            not p["pass"]
            or p["periods"] != periods
            or p["core_references"] != selections
            or p["verified_keys"] != p["expected_keys"]
            for p in proofs
        )
    ):
        raise ValueError("跨月开收盘逐组证据或核验状态不一致")
    keys = sum(p["verified_keys"] for p in proofs)
    if keys != comparison["expected_keys"] or keys != comparison["returned_keys"]:
        raise ValueError("跨月开收盘核验分母不一致")
    open_diff, close_diff = (
        max(p["maximum_price_differences"][field] for p in proofs) for field in ("open_post", "close_post")
    )
    return (
        f"{edge} · {len(proofs)} 组独立报价 · 核验 {keys:,} 个证券日 · "
        f"两月分母分别为 {months[0]['security_days']:,}、{months[1]['security_days']:,} · "
        f"后复权开盘最大差值 {open_diff:g}，收盘最大差值 {close_diff:g}"
    )


def show_early_history(reader, key):
    with st.expander("早期行情分期验收", on_change="rerun", key="early-history-" + key) as box:
        if not box.open:
            return
        pins = json.loads((PROJECT_ROOT / "config/early_history_release_v1.json").read_bytes())
        plan = reader.json(pins["plan"])
        version = st.selectbox("早期行情版本", ["最新已校验", "冻结验收"], key="early-version-" + key)
        if version == "最新已校验":
            from quant_core.early_history_live import load_live

            view = load_live(reader, pins)
        else:
            opened = reader.json(pins["open"])
            windows, window_refs = {}, {}
            for ref in pins.get("sample_windows", []):
                window = reader.json(ref)
                if (
                    window["plan"] != pins["plan"]
                    or window["opened"] != pins["open"]
                    or window["period"] in windows
                ):
                    raise ValueError("冻结报价窗口的计划或开盘发布不符")
                windows[window["period"]] = window
                window_refs[window["period"]] = ref
            refs = dict(
                open=pins["open"], progress=opened["progress"], windows=window_refs, labels=pins.get("labels")
            )
            view = dict(
                open=opened,
                progress=reader.json(refs["progress"]),
                windows=windows,
                labels=reader.json(refs["labels"]) if refs["labels"] else None,
                refs=refs,
            )
        if view["open"]["plan"] != plan["fingerprint"] or view["open"]["research_ready"] is not False:
            raise ValueError("早期行情验收与计划或用途不符")
        for evidence in [view["progress"], view["labels"], *view["windows"].values()]:
            if evidence and evidence.get("research_ready") is not False:
                raise ValueError("当前发布的用途与候选历史研究范围不符")
        refs = view["refs"]
        caption = [f"开盘验收 {refs['open']['sha256']}"]
        if refs.get("progress"):
            caption.append("Core 进度 " + refs["progress"]["sha256"])
        if refs.get("labels"):
            caption.append("全期标签 " + refs["labels"]["sha256"])
        st.caption(version + " · " + " · ".join(caption))
        stage = st.selectbox("历史回补阶段", STAGES, key="early-stage-" + key)
        table = stage_rows(plan, view, stage)
        n = table["复权开盘核验"].eq("通过").sum()
        days = int(table["已核准复权开盘"].sum())
        st.write(f"{stage} 阶段已核验 {n} / {len(table)} 个月，核准 {days:,} 个证券日的复权开盘。")
        core_count = table["Core"].eq("已发布").sum()
        label_count = table["跨月报价标签"].isin(["整月发布", "独立窗口发布"]).sum()
        st.caption(
            f"Core 已发布 {core_count} 个月 · 跨月报价标签已发布 {label_count} 个月 · 正式研究准入 0 个月"
        )
        st.dataframe(table, hide_index=True, width="stretch")
        show_review(reader, plan["fingerprint"], view["open"]["monthly"], set(table["月份"]))
        bands = band_rows(table["月份"], view["open"])
        available = bands.dropna(subset=["符合常规公式"])
        if available.empty:
            st.caption("该版本在本阶段未发布逐月涨跌停规则计数。")
        else:
            observed = int(available[list(BAND_STATES.values())].sum().sum())
            st.caption(f"涨跌停价核对 · {len(available)} 个月已发布 · {observed:,} 行行情")
            st.dataframe(bands, hide_index=True, width="stretch")
            st.caption("按历史板块及规则有效期与当日涨跌停价比较。空格表示该月没有规则核对发布。")

        for ref in pins.get("seams", []):
            seam = reader.json(ref)
            if {seam["left"], seam["right"]}.intersection(table["月份"]):
                summary = seam_summary(reader, seam, pins["plan"], view["open"]["monthly"])
                if summary is None:
                    st.caption(f"{seam['left']} → {seam['right']} 接缝在此所选行情版本没有相符的双月输入。")
                else:
                    st.write(summary)
                    st.caption("跨月接缝 SHA-256 · " + ref["sha256"])
        for month in table["月份"]:
            if month in refs.get("windows", {}):
                st.caption(f"{month} 窗口 SHA-256 · {refs['windows'][month]['sha256']}")
        st.caption(
            "报价有效数按各期限已实现的开盘收益计数；交易可实现性和历史全市场身份仍按各自验收范围使用。"
        )
