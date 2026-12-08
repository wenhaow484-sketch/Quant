"""容量感知与市值中性化组合研究展示视图（只读）。"""

from __future__ import annotations

import pandas as pd
import streamlit as st

from quant_core.capacity_portfolio import STUDY_KIND, latest_capacity_study
from quant_core.config import Settings
from ui.components import CAPACITY_LABELS, capacity_risk_banner, provenance_bar
from ui.report_layout import pct, section


def capacity_study_view(settings: Settings) -> None:
    """显示正式发布的单因子检验、成交容量和同规模账户对照。"""
    section("容量感知与市值中性化组合研究", "接入独立核准开盘竞价容量 · Newey-West (lag=20) · BH-FDR")
    doc = latest_capacity_study(settings)
    if doc is None:
        st.info(
            "尚未在本地仓库发布容量感知研究报告。"
            "可在终端运行 `python scripts/capacity_study.py run --write` 生成并固定该报告。"
        )
        return

    pub = doc.get("publication") or {}
    provenance_bar(
        dataset=STUDY_KIND,
        as_of=doc.get("window"),
        generated_at=doc.get("generated_at"),
        sha256=pub.get("sha256"),
        mode="只读绑定发布",
    )
    inputs = doc.get("inputs")
    if inputs:
        st.caption(f"冻结输入清单 SHA-256 · {inputs['sha256']}")
        with st.expander("查看输入清单与程序指纹"):
            st.text(inputs["path"])
            implementation = doc.get("implementation") or {}
            if implementation:
                st.dataframe([{"程序文件": name, "SHA-256": digest} for name, digest in sorted(implementation.items())],
                             hide_index=True, width="stretch")
    else:
        st.caption("此历史发布未登记完整的输入指纹。")
    st.warning(
        f"样本与实盘边界提示：{doc.get('notes', '')} "
        f"共评估 {doc.get('rows_evaluated', 0):,} 个证券日，其中独立核准开盘竞价 {doc.get('auction_verified_rows', 0):,} 行。"
    )

    portfolios = doc.get("portfolios") or []
    if portfolios:
        unconstrained = next((p for p in portfolios if p.get("name") == "low_amount_top4_unconstrained"), None)
        if unconstrained:
            capacity_risk_banner(
                total_fills=int(unconstrained.get("filled_orders", 0)),
                large_fills=int(unconstrained.get("fills_over_1pct_day", 0)),
                over_day_fills=int(unconstrained.get("fills_over_100pct_day", 0)),
                stale_at_end=float(unconstrained.get("end_equity", 0.0))
                * float(unconstrained.get("stale_share_at_end", 0.0)),
                end_equity=float(unconstrained.get("end_equity", 0.0)),
                in_sample_note=f"开发探索窗口 {doc.get('window')}，旧式无容量 Top4 仅作报价对照",
                has_benchmark=True,
            )

    comparisons = doc.get("comparisons") or []
    if comparisons:
        section("同规模策略与随机基准", "同一资金档和持股数分别比较，净收益差以百分点计。")
        st.dataframe([{
            "持股数": row["positions"], "初始资金（元）": row["initial_cash"],
            "策略净收益": pct(row["strategy_net_return"]), "随机基准净收益": pct(row["benchmark_net_return"]),
            "净收益差（百分点）": round(100 * row["excess_return"], 2),
        } for row in comparisons], hide_index=True, width="stretch")
    elif portfolios:
        st.caption("此历史发布未登记同规模的策略与随机基准净收益差。")

    factors = doc.get("factors") or []
    if factors:
        section("单因子：原始 vs 市值中性化残差检验", "3000万流动池 · Newey-West 异方差自相关稳健 t 统计量 + BH-FDR")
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

    if portfolios:
        section("各资金档的成交与收益")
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

    curves = doc.get("nav_curves") or {}
    if curves:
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
