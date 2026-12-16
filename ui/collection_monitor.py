"""盘后记录和按需更新的本地采集监控。"""

import streamlit as st

from quant_core.stock_names import annotate, names_for_display
from quant_core.workbench.collection import collection_status, local_time
from quant_core.workbench.coverage import EVIDENCED
from ui.collection_evidence import boards, evidence, premarket
from ui.report_layout import count, facts, grid_table, pct, section


DOMAIN = {"daily": "日线与估值", "opening_auction": "开盘竞价", "lhb": "龙虎榜", "minute_bars": "分钟线",
          "plain": "普通分钟", "post": "后复权分钟", "finance": "财务", "directory": "板块目录", "indices": "指数行情",
          "breadth": "涨跌家数", "block_members": "板块成分", "index_members": "指数成分", "quotes": "指数行情",
          "monthly": "月度归档", "signals": "盘后排名", "ths": "板块", "names": "证券简称"}
PHASE = {"waiting_for_close": "等待盘后条件", "waiting_for_daily_job": "等待日线任务",
         "waiting_for_service": "服务异常冷却", "waiting_quota": "等待额度或限速解除",
         "started": "任务启动", "fetching": "采集", "validating": "核验分区", "day_indexed": "已登记一日",
         "paused": "已暂停", "interrupted": "已中断", "needs_review": "需要复核", "window_complete": "本轮结束",
         "finished": "任务结束", "finished_with_gaps": "已结束，仍有缺口", "repair_pending": "等待重试",
         "checking_full_history": "全期验收"}
REASON = {"daily_price_difference": "分钟汇总与日线价格不一致", "request_failed": "请求失败",
          "daily_comparison_failed": "缺少日线对照", "client_daily_limit": "本地每日预算不足",
          "supplier_daily_limit": "供应商当日限额", "client_rate_limit": "本地限速",
          "client_cooldown": "请求冷却", "rate_limit": "供应商限速", "network_or_timeout": "网络异常或超时"}


def stamp(value):
    return value.strftime("%Y-%m-%d %H:%M:%S") if value else "未知"


def _worker(state, transfer):
    phase = state.get("phase")
    reason = state.get("category")
    pieces = [PHASE.get(phase, phase or "未知"), state.get("day"), "、".join(state.get("pending", [])),
              REASON.get(reason, reason), state.get("quota_module"), state.get("method")]
    if state.get("group") and state.get("groups"):
        pieces.append(f"第 {state['group']} / {state['groups']} 批")
    st.write("上次任务记录 · " + " · ".join(str(p) for p in pieces if p))
    follow = f"　·　下次检查 {stamp(state['check'])}" if state.get("check") else ""
    st.caption(f"记录时间 {stamp(state.get('updated'))}{follow}　·　记录不证明进程仍在运行。")
    if state.get("overdue"):
        st.warning("已到记录中的复查时间，尚未看到新状态。")
    elif state.get("stale"):
        st.warning("任务时间异常或已超过 30 分钟未更新，可能停滞。")
    if transfer:
        verdict = {True: "允许传输", False: "暂缓传输", None: "时效待核"}.get(transfer["ready"], "未知")
        reason = " · " + "、".join(transfer["pending"]) if transfer["pending"] else ""
        st.caption(f"历史传输许可 · {transfer['day']} · {verdict}{reason} · 隔离 {count(transfer['isolated'])} 个证券口径项"
                   f" · 核对 {stamp(transfer['checked'])} · 截止 {stamp(transfer['until'])}。仅用于传输调度，质量另验。")


def _checkpoint(state):
    if state.get("phase") in ("fetching", "validating") and state.get("day"):
        return "本批日期", state["day"]
    if state.get("phase") == "waiting_quota" and state.get("day"):
        return "额度等待断点", state["day"]
    return "任务断点", state.get("next_day") or "未指定"


def _history(snapshot):
    history, state = snapshot["history"], snapshot["state"]
    section("历史分钟补库", "只读查询 · 北京时间 " + stamp(snapshot["now"]))
    _worker(state, snapshot["transfer"])
    if history:
        last = history.get("last")
        total, have = history["expected"], history["registered"]
        st.progress(have / total, text=f"已登记 {have:,} / {total:,} 个交易日（{have/total:.1%}） · 缺 {total-have:,} 日")
        facts([_checkpoint(state),
               ("最近缺口", history["next_gap"] or "无"),
               ("最近成功登记", f"{last[1]} · {stamp(last[0])}" if last else "未知"),
               ("预计补齐日期", history["eta"] or "未知")])
        st.caption(f"冻结计划 {history['plan'][:12]} · {history['first']} 至 {history['end']} · "
                   f"近 7 天首次登记 {count(history.get('recent'))} 日。仅在任务活跃且 24 小时内有登记时按近 7 天速度估算，含等待时间。")
    else:
        st.caption("冻结计划或登记缺失，历史进度与预计补齐日期未知。")
    ledger = snapshot["billing"]
    account = ledger.get("account")
    if account:
        module = ledger["modules"]["stock_minute"]
        gib = 1024**3
        note = "供应商已限制当日请求" if account["server_blocked"] else "实际可发请求还受盘后预留和限速约束"
        st.caption(f"PandaData · {ledger['day']} 账户剩余 {account['remaining_bytes']/gib:.2f} / "
                   f"{account['budget_bytes']/gib:g} GiB · 分钟与账户共同余量 {module['remaining_bytes']/gib:.2f} GiB"
                   f" · 已计未结预留 · {note}。")
    else:
        st.caption("当日账户与分钟额度余量未知。")


def _coverage(dates, report):
    section("各域登记", "上次巡检 · " + stamp(local_time(report.get("finished"))))
    rows = []

    def add(key, unit, have=None, total=None, note=""):
        known = have is not None and total is not None and 0 <= have <= total
        rows.append(dict(domain=DOMAIN[key], latest=dates.get(key) or "未知", unit=unit,
                         done=f"{have:,} / {total:,}" if known else "未知",
                         missing=f"{total-have:,}" if known else "未知",
                         rate=pct(1-have/total, 2) if known and total else "—", note=note or "—"))

    for key in ("daily", "opening_auction", "minute_bars", "lhb"):
        row = report.get("calendar", {}).get(key, {})
        unknown = row.get("unknown", [])
        add(key, "交易日", row.get("registered"), row.get("expected"),
            f"另有 {len(unknown)} 月待核" if unknown else "")
    quotes = report.get("quotes") or {}
    add("quotes", "指数日", quotes.get("complete"), quotes.get("expected"),
        f"字段不全 {count(quotes.get('partial'))}")
    scope = report.get("membership") or {}
    for key in ("breadth", "block_members", "index_members"):
        row = scope.get(key, {})
        add(key, "指数日" if key == "breadth" else "名单", row.get("verified"), row.get("expected"),
            f"未请求 {count(row.get('unrequested'))}")
    grid_table(rows, [("domain", "数据域"), ("latest", "最新登记"), ("unit", "单位"),
                      ("done", "巡检时已登或核全 / 应有"), ("missing", "缺口"), ("rate", "缺口率"), ("note", "说明")])
    st.caption("最新登记取自当前目录。其余列为上次巡检快照，未知月份不计入分母。登记日数不能证明逐股完整。"
               f"板块目录登记至 {dates.get('directory') or '未知'}，指数成交额补充分区登记至 {dates.get('quote_amounts') or '未知'}。")
    if scope:
        st.caption(f"自 {scope['start']} 起，成分按 {scope['priority_codes']} 个重点代码在有效交易日应有的名单计。"
                   "指数行情按字段齐全计，缺口含字段不全。")


def _quality(snapshot):
    section("历史分钟质量", "冻结计划内已登记分区 · 股票日")
    rows = []
    for key, row in snapshot["quality"].items():
        total = row["expected"]
        rows.append(dict(name=DOMAIN[key], passed=count(row["passed"]), suspended=count(row["suspended"]),
                         isolated=f"{row['isolated']:,} / {total:,}", rate=pct(row["isolated"]/total if total else None, 3),
                         reasons="、".join(f"{REASON.get(k, k)} {v:,}" for k, v in row["reasons"]) or "—"))
    grid_table(rows, [("name", "口径"), ("passed", "原规则通过"), ("suspended", "停牌"),
                      ("isolated", "隔离 / 应有"), ("rate", "隔离率"), ("reasons", "隔离原因")])
    section("月度收益标签", "当前归档 · 股票日")
    rows = [dict(month=month, through=row["through"], horizon=h+" 日", valid=count(v["valid"]),
                 awaiting=count(v["awaiting"]), unavailable=count(v["unavailable"]), total=count(row["rows"]))
            for month, row in sorted(snapshot["months"].items(), reverse=True)
            for h, v in sorted(row["labels"].items(), key=lambda x: int(x[0]))]
    grid_table(rows, [("month", "归档月"), ("through", "观察至"), ("horizon", "期限"), ("valid", "可计算"),
                      ("awaiting", "未到期"), ("unavailable", "到期缺值"), ("total", "应有")])
    st.caption("未到期还要等后续交易日。到期缺值可能涉及停牌、价格或身份核验。分钟质量隔离单列，两种口径可能重复计到同一股票。")


def _issues(settings, report, audit):
    if not report:
        st.caption("暂无可用的巡检快照。")
        return
    st.caption(f"巡检交易日 {report['day']} · 核验于 {stamp(local_time(report['finished']))} · 已解释 {audit['reviewed']} 条。"
               "普通与后复权分钟分别计数。")
    show_all = st.checkbox("包含已确认停牌和有依据的财务空值", key="audit_all_rows")
    issues = [r for r in report["issues"] if show_all or r["category"] not in EVIDENCED]
    if issues:
        names = names_for_display(settings)
        st.dataframe([{"日期": r["day"], "数据": DOMAIN.get(r["domain"], r["domain"]),
                       "状态": r["category"], "数量": r["count"], "原因": REASON.get(r["reason"], r["reason"]),
                       "举例": "、".join(annotate(c, names) for c in r["codes"][:12])}
                      for r in issues], hide_index=True, width="stretch")
    else:
        st.caption("该次巡检没有需处理的记录。")


def render_monitor(settings, report, audit):
    with st.container(horizontal=True, vertical_alignment="center"):
        view = st.radio("采集监控", ["登记与缺口", "质量与标签", "巡检记录"], horizontal=True,
                        label_visibility="collapsed", key="monitor_view")
        st.button("刷新监控", key="monitor_refresh", icon=":material/refresh:")
    if view == "巡检记录":
        _issues(settings, report, audit)
        return
    snapshot = collection_status(settings)
    if snapshot["errors"]:
        st.caption("暂不可核对 · " + "、".join(snapshot["errors"]))
    if view == "质量与标签":
        _quality(snapshot)
        evidence(snapshot)
    else:
        _history(snapshot)
        premarket(snapshot)
        boards(snapshot)
        _coverage(snapshot["dates"], report)
