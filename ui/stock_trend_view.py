"""Funded long-only stock research with selectable board scope and starting capital."""

import pandas as pd
import streamlit as st

from quant_core.stock_trend_snapshot import (
    read_iteration_snapshot,
    read_moving_average_snapshot,
    read_stock_trend_snapshot,
)
from ui.components import capacity_risk_banner, provenance_bar


def stock_trend_view():
    st.subheader("股票趋势与多因子")
    try:
        doc = read_stock_trend_snapshot()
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
                if snapshot := reader():
                    studies[label] = snapshot
            except (OSError, ValueError, KeyError) as e:
                st.warning(f"{label}的摘要无法核验。{e}")
        if studies:
            detail = st.radio("对比内容", ["策略总览", *studies], horizontal=True, key="stock_trend_detail")
            if detail in studies:
                show_iteration(studies[detail], cap)
                return
    provenance_bar(dataset=doc["version"], as_of=doc["cutoff"], sha256=doc["outcome_sha"], mode="历史模拟")
    rows = [
        r
        for r in doc["rows"]
        if r["capital"] == cap and r["scope"] == ("both" if scope == "主板与创业板" else "main")
    ]
    capacity_risk_banner(
        total_fills=sum(r["fills"]["fills"] for r in rows),
        large_fills=sum(r["fills"]["large"] for r in rows),
        over_day_fills=sum(r["fills"]["over_day"] for r in rows),
        in_sample_note="近六年由日线估算成交，最近 525 日用分钟成交量复核。10 万元择时账户与不择时十只比，板块轮动与两板各半比，其余选股与三个同池账户比。3 万元单独检验小本金的整手和费用。历史排队及部分分红送股待核",
        has_benchmark=cap == 100000,
    )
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
    st.dataframe(
        t.style.format({c: "{:.2%}" for c in t.columns if c != "策略"}), hide_index=True, width="stretch"
    )
    st.caption(
        f"长期从 2021-02-02 起算，近期于 2024-10-08 独立开户，均截至 {doc['cutoff']}。压力账户将成交量上限减半、基础冲击加倍。"
        f"两板范围的九种规则均未通过研究设定的长期年化 20% 和稳健性要求。近期账户超额收益已按累计 {doc['trials']} 项检验校正。"
    )


def show_iteration(doc, capital):
    windows = doc["windows"]
    recent = windows["recent"]
    long = windows["long"]
    starts = sum(k.startswith("start_") for k in windows)
    rows = [r for r in doc["rows"] if r["capital"] == capital]
    moving = "parent" in rows[0]
    benchmark = "均线改法逐行列出同本金直接对照。" if moving else "每项改法都与同本金原各半账户比较。"
    provenance_bar(dataset=doc["version"], as_of=recent["last"], sha256=doc["outcome_sha"], mode="历史模拟")
    capacity_risk_banner(
        total_fills=sum(r["fills"]["fills"] for r in rows),
        large_fills=sum(r["fills"]["large"] for r in rows),
        over_day_fills=sum(r["fills"]["over_day"] for r in rows),
        in_sample_note=f"{benchmark}长期从 {long['first']} 起按日线估算成交，近期从 {recent['first']} 另开户，用 {recent['days']} 日分钟量复核。部分分红送股与历史排队待核",
        has_benchmark=True,
    )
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
    st.caption(
        f"{starts} 个季度起点各从现金开始走满 252 日，窗口互有重叠。压力账户把可用成交量减半、基础冲击加倍。每单位最大回撤对应的长期年化收益列为 Calmar。累计 {doc['trials']} 项检验校正后，同时通过收益、回撤和稳健性要求的改法有 {len(doc['confirmed'])} 种。"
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
