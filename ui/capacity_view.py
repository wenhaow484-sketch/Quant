"""容量感知与市值中性化组合研究展示视图（只读）。"""

from __future__ import annotations

import pandas as pd
import streamlit as st

from quant_core.capacity_portfolio import STUDY_KIND, latest_capacity_study
from quant_core.config import Settings
from ui.components import CAPACITY_LABELS, provenance_bar, research_evidence
from ui.report_layout import pct, section


def capacity_study_view(settings: Settings) -> None:
    """显示正式发布的单因子检验、成交容量和同规模账户对照。"""
    doc = latest_capacity_study(settings)
    if doc is None:
        st.info(
            "尚未在本地仓库发布容量感知研究报告。"
            "可在终端运行 `python scripts/capacity_study.py run --write` 生成并固定该报告。"
        )
        return

    portfolios = doc.get("portfolios") or []
    comparisons = doc.get("comparisons") or []
    factors = doc.get("factors") or []
    curves = doc.get("nav_curves") or {}
    sections = {
        "同规模对照": comparisons, "中性检验": factors, "资金与成交": portfolios,
        "净值曲线": curves, "版本与口径": True,
    }
    groups = [name for name, rows in sections.items() if rows]
    pub = (doc.get("publication") or {}).get("sha256")
    rated = [row.get("capacity_realism") for row in portfolios]
    count = rated.count("UNTRADABLE_QUOTE_ONLY")
    if count:
        risk = f"{count} 个组合不可交易，仅看报价"
    elif len(set(rated)) == 1:
        risk = CAPACITY_LABELS.get(rated[0], "未评级")
    else:
        risk = "分组合查看" if rated else "未提供评级"
    window = str(doc.get("window") or "区间待核").replace("..", " 至 ")
    research_evidence(version=pub[:12] if pub else None,
                      sample=f"开发集 · {window}",
                      capacity=risk, benchmark="同资金、同持股数随机组合" if comparisons else "未登记同规模对照",
                      mode="容量研究")
    if not doc.get("inputs"):
        st.caption("此历史发布未登记完整的输入指纹。")
    if portfolios and not comparisons:
        st.caption("未登记同规模策略与随机基准的净收益差。")
    for row in portfolios:
        if row.get("capacity_realism") == "UNTRADABLE_QUOTE_ONLY":
            st.warning(f"{row['label']} · {row['fills_over_1pct_day']:,}/{row['filled_orders']:,} 笔超过全天成交量的 1%，仅作报价对照。")
        if row.get("stale_share_at_end", 0) > 0:
            st.warning(f"{row['label']} · 期末滞后估值占 {row['stale_share_at_end']:.1%}，压力净值 {row['end_stress_equity']:,.0f} 元。")

    panel = st.radio("研究明细", groups, horizontal=True, key="capacity_panel", label_visibility="collapsed")
    if panel == "版本与口径":
        provenance_bar(dataset=STUDY_KIND, as_of=doc.get("window"), generated_at=doc.get("generated_at"),
                       sha256=pub, mode="只读绑定发布")
        st.write(doc.get("notes") or "该版本无补充说明。")
        st.caption(f"共 {doc.get('rows_evaluated', 0):,} 个证券日，核准竞价 {doc.get('auction_verified_rows', 0):,} 行。")
        if inputs := doc.get("inputs"):
            st.caption(f"冻结输入清单 SHA-256 · {inputs['sha256']}")
            st.text(inputs["path"])
        if implementation := doc.get("implementation"):
            st.dataframe([{"程序文件": name, "SHA-256": digest} for name, digest in sorted(implementation.items())],
                         hide_index=True, width="stretch")
    elif panel == "同规模对照":
        st.dataframe([{
            "持股数": row["positions"], "初始资金（元）": row["initial_cash"],
            "策略净收益": pct(row["strategy_net_return"]), "随机基准净收益": pct(row["benchmark_net_return"]),
            "净收益差（百分点）": round(100 * row["excess_return"], 2),
        } for row in comparisons], hide_index=True, width="stretch")
    elif panel == "中性检验":
        section("市值中性化前后", "3000 万流动池 · Newey-West (lag=20) · BH-FDR")
        fdf = pd.DataFrame(
            [
                {
                    "因子": row["label"],
                    "原始 RankIC": row["raw_rank_ic"],
                    "原始 NW-t": row["raw_nw_t"],
                    "原始 FDR q": row["raw_fdr_q"],
                    "市值中性 RankIC": row["neutral_rank_ic"],
                    "市值中性 NW-t": row["neutral_nw_t"],
                    "本轮 FDR q": row["neutral_fdr_q"],
                    "累计账本 FDR q": row.get("cumulative_fdr_q", row["neutral_fdr_q"]),
                    "FDR 分母(本轮/累计)": f"{row.get('batch_fdr_m', len(factors))}/{row.get('cumulative_fdr_m', len(factors))}",
                    "通过严格中性准入(t≥3且q<0.05)": "通过" if row["passes_strict_neutral_gate"] else "未通过",
                }
                for row in factors
            ]
        )
        st.dataframe(fdf, hide_index=True, width="stretch")

    elif panel == "资金与成交":
        pdf = pd.DataFrame(
            [
                {
                    "组合方案": p["label"],
                    "初始资金（元）": p.get("initial_cash"),
                    "累计净收益": pct(p["net_return"]),
                    "年化收益": pct(p["annualized_return"]),
                    "最大回撤": pct(p["max_drawdown"]),
                    "夏普": p["sharpe"],
                    "日均现金占比": pct(p["mean_cash_weight"]),
                    "平均持仓数": p["mean_positions"],
                    "成交订单": p["filled_orders"],
                    "未成交订单": p.get("blocked_orders"),
                    "费用及冲击成本（元）": p.get("total_costs_cny"),
                    "总换手(倍)": p["gross_turnover_x"],
                    "超1%日额笔数": f"{p['fills_over_1pct_day']:,}/{p['filled_orders']:,}",
                    "超100%日额笔数": p["fills_over_100pct_day"],
                    "期末压力净值": f"{p['end_stress_equity']:,.0f}",
                    "容量评级": CAPACITY_LABELS.get(p["capacity_realism"], p["capacity_realism"]),
                }
                for p in portfolios
            ]
        )
        st.dataframe(pdf, hide_index=True, width="stretch")

    elif panel == "净值曲线":
        section("净值曲线对照（初始资金 = 1.0）")
        label_map = {p["name"]: p["label"] for p in portfolios}
        if len(set(label_map.values())) != len(label_map):
            for item in portfolios:
                if item.get("initial_cash") is not None:
                    label_map[item["name"]] = f"{item['label']} · {item['initial_cash']:,.0f} 元"
        frames: dict[str, pd.Series] = {}
        for name, points in curves.items():
            if not points:
                continue
            s = pd.Series(
                [pt["nav"] for pt in points],
                index=pd.to_datetime([pt["date"] for pt in points]),
                name=label_map.get(name, name),
            )
            frames[label_map.get(name, name)] = s
        if frames:
            st.line_chart(pd.DataFrame(frames))
