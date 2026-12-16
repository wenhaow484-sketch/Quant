"""Comparison by immutable publication id, independent of personal names and SQLite."""

from __future__ import annotations

from collections import Counter

import pandas as pd
import streamlit as st

from quant_core.workbench.studies import publication_list, account_comparison
from ui.components import research_evidence
from ui.navigation import within_page
from ui.report_layout import section, pct

LEVELS = {
    "source_snapshot": "保有源码快照",
    "hash_only": "只有哈希，缺原源码",
    "pinned_worker": "冻结源码执行",
    "verified_outputs": "结果与凭证已核对",
    "study_sources": "保有研究代码",
}
FAMILIES = {"lab": "研究实验", "capacity": "容量组合", "trend": "趋势研究"}
MODES = {
    "train": "训练与回测",
    "replay": "复用预测",
    "prepare": "样本准备",
    "coverage": "覆盖检查",
    "diagnose": "因子诊断",
    "stock_trends": "趋势与多因子",
    "stock_iterations": "策略组合迭代",
    "stock_moving_averages": "均线趋势",
    "capacity": "容量组合",
}


def _comparison(rows):
    samples = {f"{a['assumptions']['start']} 至 {a['assumptions']['end']}" for a in rows}
    benchmark = {a["assumptions"]["benchmark"] or "未设置" for a in rows}
    research_evidence(
        mode="历史对比",
        version="输入 "
        + " / ".join(dict.fromkeys(a["assumptions"]["inputs"][:10] for a in rows))
        + " · 发布 "
        + " / ".join(dict.fromkeys(a["source"][:10] for a in rows)),
        sample=next(iter(samples)) if len(samples) == 1 else "日期不同，请逐列查看",
        capacity=" / ".join(sorted({a["capacity"] for a in rows})),
        benchmark=" / ".join(sorted(benchmark)),
    )
    fields = {
        "start": "起始日",
        "end": "截止日",
        "phases": "调仓起点",
        "inputs": "数据版本",
        "benchmark": "基准",
        "benchmark_source": "基准来源",
        "fees": "费率",
        "segments": "分段费率",
        "stamp_policy": "印花税",
        "implementation": "代码版本",
        "account": "执行规则",
        "algorithm": "评分方法",
        "horizon": "标签期",
        "finance": "财务口径",
        "factor_set": "因子集合",
        "prediction_settings": "候选池或训练设置",
    }
    different = [
        label
        for name, label in fields.items()
        if any(r["assumptions"][name] != rows[0]["assumptions"][name] for r in rows[1:])
    ]
    if different:
        message = "对照差异包括" + "、".join(different) + "。"
        if len(different) > 1:
            st.warning(message + "多项条件同时变化，无法单独判断一个因子的贡献。")
        else:
            st.info(f"差异项 · {different[0]}")
    elif len({r["prediction"] for r in rows}) > 1:
        st.warning("登记条件一致，但预测文件不同。请核对训练版本、预测来源与样本。")
    elif len(rows) > 1:
        st.caption("数据、日期、起点、执行规则、费用与基准一致。历史比较不构成新的样本外验证。")
    matrix = {}
    for i, row in enumerate(rows):
        a = row["assumptions"]
        f = a["fees"]
        contract = a["account"]
        matrix[f"{i + 1} · {row['id'][:8]} / 组 {row['number']}"] = {
            "扣费收益中位数": pct(row["median"]),
            "全部起点范围": f"{pct(row['worst'])} 至 {pct(row['best'])}",
            "最大回撤中位数": pct(row["drawdown"]),
            "相对净值收益中位数": pct(row["excess"]),
            "回测区间": a["start"] + " 至 " + a["end"],
            "调仓起点": str(len(a["phases"])) + " 个",
            "策略资金": f"{contract['initial_cash']:,.0f} 元",
            "持股上限": str(contract["max_positions"]),
            "持有 / 调仓": f"{contract['hold_market_days']} / {contract['rebalance_interval']} 个交易日",
            "费用与滑点": f"佣金万{f['commission'] * 10000:g}，最低 {f['minimum']:g} 元，滑点 {f['slippage'] * 10000:g} bp",
            "印花税": "分日期税率" if a["stamp_policy"] == "dated_cn_v1" else f"{f['stamp']:.3%}",
            "分段费率": f"{len(a['segments'])} 段",
            "对照基准": a["benchmark"] or "未设置",
            "预测方法": str(a["algorithm"] or "沿用冻结预测"),
            "标签期": f"{row['horizon']} 个交易日",
            "因子": ", ".join(row["factors"]) or "沿用冻结版本",
            "财务口径": row["finance"] or "沿用预测",
            "模型编号": row["model"][:16],
            "预测指纹": row["prediction"][:16],
            "数据指纹": a["inputs"][:16],
            "代码指纹": (a["implementation"] or "未保留")[:16],
            "假设指纹": row["parameters"][:16],
            "复现条件": LEVELS[row["level"]],
            "正式发布": row["source"][:16],
        }
    frame = pd.DataFrame(matrix).rename_axis("对比项")
    compact = [
        "扣费收益中位数",
        "全部起点范围",
        "最大回撤中位数",
        "相对净值收益中位数",
        "预测方法" if len(samples) == 1 else "回测区间",
        "调仓起点",
        "策略资金",
        "持股上限",
        "复现条件",
    ]
    full = st.toggle("显示全部参数", key="full_comparison")
    st.dataframe(frame if full else frame.loc[compact], width="stretch", height=490 if full else "content")
    with st.expander("核对完整参数与版本", key="comparison_record", on_change="rerun") as record:
        if record.open:
            st.json(rows, expanded=False)


def formal_page(settings):
    entries = publication_list(settings)
    if not entries:
        st.info("当前数据仓库尚无已登记的正式发布。")
        return
    families = Counter(i["family"] for i in entries)
    levels = Counter(i["level"] for i in entries)
    labels = " · ".join(f"{v} {families[k]}" for k, v in FAMILIES.items())
    section("跨实验对比", f"{len(entries)} 份发布")
    links = {
        f"{entry['id']}/{case['case']}": f"{entry['id'][:8]} · 第 {case['case'] + 1} 组 · {case['algorithm'] or '冻结预测'} · "
        f"{case['window'][0]} 至 {case['window'][1]}"
        for entry in entries
        if entry["mode"] in ("train", "replay")
        for case in entry["cases"]
    }
    if links:
        requested = st.query_params.get("runs", "").split(",")
        defaults = list(dict.fromkeys(k for k in requested if k in links))[:4]
        if requested != [""] and requested != defaults:
            st.warning("链接中存在未登记或超出四组的账户。请核对所选组合。")
        with st.expander("选择对照账户", expanded=not defaults, key="formal_picker"):
            selected = st.multiselect(
                "已发布账户",
                links,
                default=defaults,
                format_func=links.get,
                key="formal_cases",
                max_selections=4,
                placeholder="选择账户，最多四组",
                label_visibility="collapsed",
            )
        within_page(runs=",".join(selected))
        if selected:
            _comparison(account_comparison(settings, entries, selected))
    if levels["hash_only"]:
        st.caption(f"{levels['hash_only']} 份缺原源码，仅可核对结果。")
    with st.expander("正式发布记录", key="formal_catalog", on_change="rerun") as directory:
        if not directory.open:
            return
        st.caption(labels)
        st.dataframe(
            [
                {
                    "类别": FAMILIES[i["family"]],
                    "内容": MODES.get(i["mode"], i["mode"]),
                    "版本": i["id"][:12],
                    "对照组数": len(i["cases"]),
                    "复现条件": LEVELS[i["level"]],
                    "输入": i["inputs"][:12],
                    "来源": i["publication"]["sha256"][:16],
                }
                for i in entries
            ],
            hide_index=True,
            width="stretch",
            height=350,
        )
        selected = st.selectbox(
            "核对发布清单",
            list(range(len(entries))),
            index=None,
            format_func=lambda i: MODES.get(entries[i]["mode"], entries[i]["mode"])
            + " · "
            + entries[i]["id"][:12],
        )
        if selected is not None:
            st.json(entries[selected], expanded=False)
