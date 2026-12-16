"""Funded long-only stock research with selectable board scope and starting capital."""

import pandas as pd
import streamlit as st

from quant_core.stock_trend_snapshot import (
    read_iteration_snapshot,
    read_moving_average_snapshot,
    read_stock_trend_snapshot,
)
from quant_core.research_stats import classify_capacity_realism
from ui.components import CAPACITY_LABELS, provenance_bar, research_evidence


def stock_trend_view(settings=None):
    try:
        doc = read_stock_trend_snapshot(settings)
    except (OSError, ValueError, KeyError) as e:
        st.error(f"本地研究摘要无法核验。{e}")
        return
    if doc is None:
        st.info("本地尚未发布股票趋势研究结果。")
        return
    left, right = st.columns(2)
    scope = left.radio("交易范围", ["主板与创业板", "仅主板"], horizontal=True, key="stock_trend_scope")
    cap = right.radio(
        "起始资金",
        [100000, 30000],
        format_func=lambda x: f"{x // 10000} 万元",
        horizontal=True,
        key="stock_trend_capital",
    )
    if scope == "主板与创业板":
        studies = {}
        for label, reader in (
            ("各半组合迭代", read_iteration_snapshot),
            ("均线趋势跟踪", read_moving_average_snapshot),
        ):
            try:
                if snapshot := reader(settings):
                    studies[label] = snapshot
            except (OSError, ValueError, KeyError) as e:
                st.warning(f"{label}的摘要无法核验。{e}")
        if studies:
            detail = st.radio("对比内容", ["策略总览", *studies], horizontal=True, key="stock_trend_detail")
            if detail in studies:
                show_iteration(studies[detail], cap)
                return
    rows = [
        r
        for r in doc["rows"]
        if r["capital"] == cap and r["scope"] == ("both" if scope == "主板与创业板" else "main")
    ]
    if not rows:
        st.info("此版本没有选定范围和资金档的记录。")
        return
    _evidence(doc, rows, "2021-02-02", "2024-10-08", doc["cutoff"],
              "同池或对应原策略" if cap == 100000 else "未设同资金对照")
    if scope == "主板与创业板":
        st.caption("两板九种规则均未通过长期年化 20% 与稳健性要求。")
    expanded = st.toggle("全部指标", key="trend_all")
    t = pd.DataFrame(
        [
            {
                "策略": r["rule"],
                "长期年化": r["cagr"],
                "长期最大回撤": r["dd"],
                "长期平均现金": r["cash"],
                "近期累计收益": r["recent"],
                **({"近期最大回撤": r["recent_dd"]} if "recent_dd" in r else {}),
                "近期压力收益": r["stress"],
                "创业板买入金额占比": r["gem"],
                **({"近期对照收益": r["benchmark"]} if cap == 100000 else {}),
            }
            for r in rows
        ]
    )
    if not expanded:
        t = t[["策略", "长期年化", "长期最大回撤", "近期累计收益", *(["近期对照收益"] if cap == 100000 else [])]]
    st.dataframe(
        t.style.format({c: "{:.2%}" for c in t.columns if c != "策略"}), hide_index=True, width="stretch"
    )
    with st.expander("成交与对照口径", on_change="rerun", key="trend_rules") as rules:
        if rules.open:
            provenance_bar(dataset=doc["version"], as_of=doc["cutoff"], sha256=doc["outcome_sha"], mode="历史模拟")
            _fill_counts(rows)
            st.write("长期按日线估算，近期独立开户，用 525 日分钟量复核。压力账户将成交量上限减半、基础冲击加倍。")
            if cap == 100000:
                st.write("择时与不择时十只比，板块轮动与两板各半比，其余选股与三个同池账户比。")
            else:
                st.write("3 万元单独检验小本金的整手和费用。")
            st.caption(f"近期超额收益按累计 {doc['trials']} 项检验校正。")


def _fill_counts(rows):
    st.dataframe([
        {"策略": row["rule"], "成交笔数": row["fills"]["fills"], "超过当日量 1%": row["fills"]["large"],
         "超过全天成交量": row["fills"]["over_day"]} for row in rows
    ], width="stretch", hide_index=True)


def _evidence(doc, rows, start, recent, cutoff, benchmark):
    # Use the most restrictive result. A small, impossible account must not be diluted by a large one.
    grades = set()
    for row in rows:
        fills = row["fills"]
        grades.add(classify_capacity_realism(total_fills=fills["fills"], fills_over_1pct_day=fills["large"],
                                             fills_over_100pct_day=fills["over_day"]))
    rating = next(CAPACITY_LABELS[k] for k in ("UNTRADABLE_QUOTE_ONLY", "CAPACITY_CONSTRAINED",
                                              "NO_FILLS", "TRADABLE") if k in grades)
    research_evidence(version=f"{doc['outcome_sha'][:12]} · 截至 {cutoff}",
                      sample=f"长期 {start} 起，近期 {recent} 起",
                      capacity=rating if len(grades) == 1 else "含" + rating,
                      benchmark=benchmark, mode="历史模拟")
    st.caption("日线估算，近期用分钟量复核。历史排队和部分分红送股待核。")


def show_iteration(doc, capital):
    windows = doc["windows"]
    recent = windows["recent"]
    long = windows["long"]
    starts = sum(k.startswith("start_") for k in windows)
    rows = [r for r in doc["rows"] if r["capital"] == capital]
    if not rows:
        st.info("该资金档没有发布结果。")
        return
    moving = "parent" in rows[0]
    _evidence(doc, rows, long["first"], recent["first"], recent["last"],
              "同本金逐行对照" if moving else "同本金原各半账户")
    table = pd.DataFrame(
        [
            {
                "优先级与买入规则": r["rule"],
                **({"直接对照": r["parent"]} if moving else {}),
                "长期年化": r["cagr"],
                "长期最大回撤": r["dd"],
                "近期累计": r["recent"],
                "近期最大回撤": r["recent_dd"],
                "近期压力累计": r["stress"],
                **({"长期平均现金": r["long_cash"], "近期平均现金": r["recent_cash"]} if moving else {}),
                "长期夏普": r["sharpe"],
                "长期Calmar": r["calmar"],
                "跑赢起点数": f"{r['wins']}/{starts}" if r["wins"] is not None else "—",
                "校正q": r["q"],
            }
            for r in rows
        ]
    )
    formats = {
        col: "{:.2%}" for col in ("长期年化", "长期最大回撤", "近期累计", "近期最大回撤", "近期压力累计")
    }
    formats.update({"长期夏普": "{:.2f}", "长期Calmar": "{:.2f}", "校正q": "{:.3f}"})
    if moving:
        formats.update({"长期平均现金": "{:.2%}", "近期平均现金": "{:.2%}"})
    st.dataframe(table.style.format(formats, na_rep="—"), width="stretch", hide_index=True)
    st.caption(f"校正 {doc['trials']} 项检验后，通过全部要求的改法有 {len(doc['confirmed'])} 种。")
    with st.expander("对照方法与版本", on_change="rerun", key="trend_method") as method:
        if method.open:
            _fill_counts(rows)
        provenance_bar(dataset=doc["version"], as_of=recent["last"], sha256=doc["outcome_sha"], mode="历史模拟")
        st.caption(f"近期独立开户，以 {recent['days']} 日分钟量复核。")
        st.caption(
            f"{starts} 个季度起点各从现金开始走满 252 日，窗口互有重叠。压力账户把可用成交量减半、基础冲击加倍。每单位最大回撤对应的长期年化收益列为 Calmar。"
        )
        if moving:
            st.caption(
                "主板和创业板各用一半本金，只做多。板块等权指数按周末收盘判断，个股按月末收盘判断，最早下一交易日成交。暂停买入允许原持仓继续持有，退出规则则按可成交数量卖出。"
            )
    if extra := doc.get("extra_day"):
        original = extra["accounts"][f"split/{capital}"]
        paused = extra["accounts"][f"split_pause/{capital}"]
        st.caption(
            f"{extra['date']} 另以现金开户检验一天。原各半成交 {original['filled_orders']}/{original['orders']} 笔，收盘账面 {original['marked_return']:+.2%}。弱市暂停买入版提交 {paused['orders']} 笔，收盘账面 {paused['marked_return']:+.2%}。该日单列，买入股票受 T+1 限制。"
        )
