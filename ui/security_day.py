"""Render immutable inputs and the selected account's signal-day orders."""

import pandas as pd
import streamlit as st
from ui.stock_notes import stock_frame, stock_text

from quant_core.backtest_contract import BacktestContract
from quant_core.security_day import CONNECTION, inspect_day
from quant_core.top4_ranking import rank_candidates
from quant_core.workbench_api import readonly_connection
from ui.report_sources import SOURCE_ERRORS, source_issue


@st.cache_data(show_spinner=False, max_entries=96)
def score_days(files):
    paths = [path for path, digest in files]
    with readonly_connection(config=CONNECTION) as con:
        dates = con.execute("SELECT DISTINCT trade_date FROM read_parquet(?) ORDER BY 1", [paths]).fetchall()
    return [str(day)[:10] for (day,) in dates]


@st.cache_data(show_spinner=False, max_entries=48)
def frozen_daily_ranks(files, day, contract):
    paths = [path for path, digest in files]
    with readonly_connection(config=CONNECTION) as con:
        candidates = con.execute(
            "SELECT stock_code,security_id,trade_date,score AS xgb FROM read_parquet(?) WHERE trade_date=?",
            [paths, day],
        ).df()
    return rank_candidates(candidates, "xgb", BacktestContract.from_record(contract))[
        ["stock_code", "rank", "score"]
    ]


@st.cache_data(show_spinner=False, max_entries=256)
def score_table(files, day, code):
    paths = [path for path, digest in files]
    with readonly_connection(config=CONNECTION) as con:
        return con.execute(
            "SELECT stock_code, rank, score FROM read_parquet(?) "
            "WHERE trade_date=? AND (?='' OR stock_code=?) ORDER BY rank LIMIT 50",
            [paths, day, code, code],
        ).df()


def render_security_day(
    reader,
    model,
    account,
    day,
    code,
    inputs,
    audit,
    finance=None,
    windows=None,
    replayed_rank=None,
    formulas=None,
    mining=None,
):
    try:
        view = inspect_day(reader, model, account, day, code, inputs, audit, finance, windows)
        if mining and view["identity"]:
            from quant_core.security_day import rows, one

            record = reader.json(mining["release"])
            partition = record["panels"][day[:7]]
            values = one(rows(reader, partition, day, code), view["identity"])
            if not values:
                raise ValueError("准入因子分区缺少所选证券日")
            for factor in view["factors"]:
                key = factor["字段"]
                if key in mining["factors"]:
                    if key not in record["admitted"]:
                        raise ValueError("未找到该版本的因子准入证据")
                    value = values[key]
                    factor.update(
                        因子=record["factors"][key]["name"],
                        原始值=value,
                        状态="可用" if pd.notna(value) else "缺失",
                    )
                    view["sources"].append((factor["因子"], partition["sha256"]))
        if formulas and view["identity"]:
            from quant_core.lab_market_formulas import published_jobs
            from quant_core.security_day import rows, one

            _, jobs = published_jobs(reader, formulas, inputs["acceptance"])
            for factor in view["factors"]:
                key = factor["字段"]
                if key in jobs:
                    job, _ = jobs[key]
                    part = reader.json(job["months"][day[:7]])
                    if part["definition"] != job["definition"] or part["period"] != day[:7]:
                        raise ValueError("证券日公式版本不一致")
                    value = one(rows(reader, part["data"], day, code), view["identity"])
                    if not value:
                        raise ValueError("公式缺少所选证券日")
                    factor.update(
                        因子=formulas["factors"][key]["name"],
                        原始值=value["value"],
                        状态="可用" if value["status"] == "valid" else value["status"],
                    )
                    view["sources"].append((factor["因子"], part["data"]["sha256"]))
    except SOURCE_ERRORS as exc:
        st.warning("证券日证据待核 · " + source_issue(exc))
        return
    st.markdown("#### 证券日透视")
    if not view["identity"]:
        st.info(f"{stock_text(code)} 在 {day} 的冻结量价分区没有记录。")
        return
    base = view["base"]
    score = view["score"]
    st.caption(f"{stock_text(code)} · {day} · 稳定身份 {stock_text(view['identity'])}")
    st.write(
        f"入池状态 {base['entry_status']}　·　特征可用时间 {base['feature_available_at']}　·　最早决策时间 {base['earliest_decision_at']}"
    )
    if score:
        version = score.get("model_version")
        if not version:
            decision = pd.Timestamp(base["earliest_decision_at"])
            if decision.tzinfo:
                decision = decision.tz_convert("Asia/Shanghai")
            eligible = [v for v in model.get("versions", []) if v["valid_from"] <= str(decision.date())]
            version = max(eligible, key=lambda v: v["valid_from"])["version"] if eligible else model["id"]
        rank_text = (
            f"按原契约复算排名 {replayed_rank}" if replayed_rank is not None else f"存档排名 {score['rank']}"
        )
        st.write(f"模型批次 {version}　·　分数 {score['score']:.8g}　·　{rank_text}")
    else:
        st.info("当日预测档案没有这只证券的分数。")
    st.dataframe(pd.DataFrame(view["factors"]), hide_index=True, width="stretch")
    if view["money"]:
        money = view["money"]
        st.caption(
            f"报告期 {money['report_period']} · 首次披露 {money['first_disclosure']} · 来源状态日 {money['source_state_day']}"
        )
        amounts = [{"科目": k, "金额（元）": v} for k, v in money.items() if k.endswith("_cny")]
        st.dataframe(pd.DataFrame(amounts), hide_index=True, width="stretch")
        if view["evidence"]:
            merged = pd.concat(view["evidence"], ignore_index=True)
            fields = [
                "source",
                "report_period",
                "part",
                "field",
                "family",
                "role",
                "term",
                "pub",
                "received",
                "route",
                "witness",
            ]
            st.dataframe(merged[[col for col in fields if col in merged]], hide_index=True, width="stretch")
        else:
            st.caption("此证券日未发布逐项公告凭据。")
    elif finance is None:
        st.caption("该冻结量价模型未登记财务发布。")
    else:
        st.caption("所选财务版本无此证券日的底稿。")
    orders = view["orders"]
    st.caption(f"信号对应原始订单 {len(orders)} 笔 · 所选账户全部调仓起点")
    if len(orders):
        st.dataframe(stock_frame(orders), hide_index=True, width="stretch")
    st.caption("发布文件 SHA-256")
    st.dataframe(pd.DataFrame(view["sources"], columns=["来源", "SHA-256"]), hide_index=True, width="stretch")
