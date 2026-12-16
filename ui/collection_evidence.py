"""Present historical supplements separately from frozen source partitions."""

import streamlit as st

from quant_core.workbench.collection import local_time
from ui.report_layout import count, grid_table, pct, section


def _time(value):
    parsed = local_time(value)
    return parsed.strftime("%m-%d %H:%M") if parsed else "未知"


def _cycle_note(code):
    if not code:
        return ""
    labels = {
        "premarket_account_hold": "账户余量不足或已暂停", "premarket_module_hold": "名单查询额度不足",
        "premarket_rate_hold": "请求频率受限", "premarket_cooldown": "供方等待期",
        "premarket_quota_unavailable": "暂时无法核实账本", "premarket_quota_policy_changed": "额度设置变化",
        "day_already_claimed": "已做过本日尝试", "premarket_day_already_claimed": "本日已有请求占位",
        "LockHeldError": "其他任务正在写入", "premarket_preflight_changed": "预检后版本变化",
        "anchor_changed": "盘后版本有变", "incomplete_observation": "当日状态有缺口",
        "authentication": "认证未通过", "network_or_timeout": "连接失败或超时",
        "empty": "供方返回空表", "response_size_limit": "回包超出上限",
        "invalid_final_clock": "结束时间未通过", "invalid_preflight_clock": "已错过盘前时点",
        "calendar_or_previous_close_unverified": "交易日或前日回执待核",
    }
    return " · " + labels.get(code, "证据不足，需查巡检回执")


def _roster_lines(state):
    counts = state["counts"]
    trade, suspended, st_method = "get_trade_list", "get_suspended_list", "get_st_list"
    calls = {c["method"]: c for c in state.get("calls", [])}

    def observed(method):
        row = calls.get(method, {})
        return row.get("state") == "observed" and type(row.get("shsz_rows")) is int and row["shsz_rows"] > 0

    def describe(method):
        row = calls.get(method, {})
        if observed(method):
            return f"沪深 {count(row['shsz_rows'])} 行"
        return {"empty": "空表，状态未知", "not_attempted": "未请求"}.get(row.get("state"), "未核实")

    details = " · ".join(label + describe(method) for method, label in (
        (trade, "交易名单"), (suspended, "停牌状态"), (st_method, "风险警示状态")))
    changed = (count(counts["roster_extras"]) if observed(trade) and observed(suspended) else "未知")
    note = (f"三项可比 {count(counts['comparable'])} / {count(counts['previous'])}，"
            f"缺失或冲突 {count(counts['missing_or_conflicting'])}，新增名单代码 {changed}。"
            "仅观察，缺价格限制与公司行动。")
    return details, note


def premarket(snapshot):
    record = snapshot.get("premarket")
    if not record:
        return
    target = record["target"] or "交易日待核"
    state = "凭证已过期，需复查，没有买卖指令" if record["stale"] else "未通过，没有买卖指令"
    section("盘前检查", f"{target} · {state}")
    stamp = _time(record["finished_at"])
    st.caption(f"上次检查 {stamp} · 截止 09:15 · 回执 {record['receipt']['sha256'][:12]} · "
               "本页只读，不启动巡检或下单。")
    if record.get("cycle_unverified"):
        st.caption("单次巡检的结果无法核实，不能用上次通知确认今天已检查。")
    elif cycle := record.get("last_cycle"):
        traffic = {True: "已请求", False: "未请求", None: "发送情况未知"}[cycle["sent"]]
        cause = cycle["capture_reason"] or cycle["refresh_reason"]
        notes = _cycle_note(cause)
        mismatch = "" if cycle["notice_matches"] else " · 之后通知有变"
        late = "" if cycle["finished_before_cutoff"] else " · 截止时间未通过"
        st.caption(f"单次巡检 · {_time(cycle['finished_at'])} · {traffic}{notes}{late}{mismatch} · "
                   f"{cycle['receipt']['sha256'][:12]}")
    if record.get("observations") and record.get("studies"):
        audit = record["observations"]
        risk = record["studies"]["long"]
        st.caption(f"旧观察榜按时封存 {audit['timely']} / {audit['observations']} 期 · "
                   f"历史趋势结果 {risk['exceeds']} / {risk['n']} 组长期回撤超过 "
                   f"{pct(record['studies']['threshold'], 0)}。仅复查旧记录。")
    if study := record.get("study_audit"):
        st.caption(f"研究观察 · {count(study['rows'])} 行保留 {count(study['candidates'])} 个候选证券日。"
                   f"{study['signals']} 期中仅 {study['timely_check']} 期具备及时的同版日线检查。"
                   f"未计算收益 · {study['version'][:12]}")
    capacity = ((snapshot.get("evidence") or {}).get("items") or {}).get("capacity")
    if capacity and study and capacity["study"] == study["version"]:
        st.caption(f"一手历史报价核对 · 截至 {capacity['through']}，四组已开盘 {capacity['elapsed']} 个位置，"
                   f"基础条件通过 {capacity['base']}，压力条件通过 {capacity['stress']}。"
                   f"待定 {capacity['pending']}，正式可用信号 {capacity['admitted']}。"
                   f"未估算收益 · {capacity['version'][:12]}")
    state = record.get("market_observation", {})
    if state.get("counts"):
        details, note = _roster_lines(state)
        st.caption(f"当日状态 · {_time(state['checked_at'])} · {details}")
        st.caption(note)
    elif state:
        st.caption("当日状态未取回，不能沿用昨天的交易状态。")
    if state.get("manifest"):
        stamp = _time(state.get("confirmed_at") or state.get("published_at"))
        window = {True: "截止前可读", False: "未在截止前确认可读"}.get(state.get("before_cutoff"), "发布时间待核")
        complete = "仅观察" if state.get("status") == "early_observation_only" else "取证不完整"
        st.caption(f"当日回执 {stamp} · {window} · {complete} · "
                   f"认证 {count(state.get('authentication_transfers'))} 次，业务 {count(state.get('business_transfers'))} 次。")
    quality = ((snapshot.get("evidence") or {}).get("items") or {}).get("bounds")
    if quality:
        st.caption(f"数据限制 · 截至 {quality['through']} 的分钟库存在价量差异。"
                   "详情见「质量与标签」中的成交均价核对，禁止据此假定能成交。")
    archive = ((snapshot.get("evidence") or {}).get("items") or {}).get("archive")
    if archive:
        first, backup = [archive["groups"][k] for k in ("primary", "reserve")]
        st.caption(f"旧榜事后核对 · 截至 {archive['through']}，正选 {first['conditions']} / {first['slots']}，"
                   f"备选 {backup['conditions']} / {backup['slots']} 通过报价与容量条件。"
                   f"没有实际成交证据 · {archive['version'][:12]}")
    st.caption("。".join(dict.fromkeys(record["warnings"] + record["messages"])) + "。")


def boards(snapshot):
    receipt = snapshot.get("ths_receipt")
    register = snapshot.get("evidence") or {}
    saved = register.get("boards")
    if not receipt and not saved:
        return
    section("板块历史补库", "历史成分只覆盖重点代码，未证实完整历史目录")
    if receipt:
        state = {"checkpoint": "保留断点", "processed": "本轮完成", "running": "开始记录",
                 "published_with_gaps": "已登记，仍有缺口", "quota_reserve": "等待额度",
                 "provider_paused": "供方暂停", "error": "异常"}.get(receipt["status"], receipt["status"])
        budget = receipt["budget"]
        cells = sum(budget["charged_or_reserved"].values())
        stamp = _time(receipt.get("finished") or receipt["started"])
        st.caption(f"最近一轮 {stamp} · {state} · 业务请求 {count(budget['calls'])} 次 · "
                   f"已计费或预留 {count(cells)} 格 · 回执 {receipt['receipt']['sha256'][:12]}")
    case = register.get("items", {}).get("indexcheck")
    if case:
        verdict = "仍缺价格字段" if case["state"] == "price_still_missing" else "独立复核，待验收"
        st.caption(f"{case['code']} · {case['through']} 复查{verdict}，正式分区保持原值。")
    if not saved:
        return
    if not receipt or receipt["receipt"] != saved["receipt"]:
        st.caption("最近一轮与下表快照的回执不同，以下数字仅代表上次完整复核。")
    rows = []
    for _, interval in sorted(saved["progress"].items(), reverse=True):
        for key, label in [("index_members", "指数"), ("block_members", "板块")]:
            dates = interval[key]
            if dates.get("fully_verified_days"):
                st.caption(f"{label}成分 · 重点代码名单齐全的有 {count(dates['fully_verified_days'])} 个交易日，"
                           f"最早 {dates['first_full_date']}，最近 {dates['latest_full_date']}。")
        scope = f"{interval['start'][:4]}–{interval['end'][:4]}"
        quotes = interval["quotes"]
        for name, have, total, tip in [
            ("指数行情", quotes["complete"], quotes["expected"],
             f"缺行 {count(quotes['missing'])}，字段不全 {count(quotes['partial'])}"),
            ("涨跌家数", *(_coverage(interval["breadth"]))),
            ("指数成分", *(_coverage(interval["index_members"]))),
            ("板块成分", *(_coverage(interval["block_members"]))),
        ]:
            rows.append(dict(scope=scope, name=name, done=f"{have:,} / {total:,}", gap=count(total-have),
                             rate=pct(1-have/total if total else None, 4), tip=tip))
    grid_table(rows, [("scope", "年份"), ("name", "内容"), ("done", "核全 / 应有"), ("gap", "缺口"),
                      ("rate", "缺口率"), ("tip", "缺口构成")])
    st.caption(f"截至 {saved['through']} · 快照 {_time(register['published_at'])} · 目录 {saved['catalogue'][:12]}。"
               "行情和家数按指数日，成分按名单。以下盘后快照保留当时读数。")


def _coverage(row):
    return (row["verified"], row["expected"],
            f"未请求 {count(row['unrequested'])}，已查仍缺 {count(row['known_gaps'])}")


def _bounds(items):
    item = items.get("bounds")
    if not item:
        return
    section("成交均价核对", f"按股与元 · {item['start']} 至 {item['through']} · 冻结 {item['days']} 日")
    table = []
    for name, key in (("原库", "plain"), (item["through"], "latest"), ("独立补证", "supplement")):
        row = item[key]
        table.append(dict(name=name, volume=count(row["active"]), gap=count(row["over_yuan"]),
                          rate=pct(row["over_yuan"]/row["active"] if row["active"] else None, 3),
                          below=count(row["below"]), above=count(row["above"]),
                          empty=count(row["unknown_units"])))
    grid_table(table, [("name", "范围"), ("volume", "有成交分钟"), ("gap", "超界逾 1 元"),
                       ("rate", "占比"), ("below", "低于下限"), ("above", "高于上限"), ("empty", "量额未核")])
    st.caption("用成交股数乘分钟最低价和最高价，得到成交额区间。上表按金额差超过 1 元统计，"
               "全部差异另存。量额未核的分钟保留空值。最近一日已包含在原库，独立补证另计。")
    main = item["plain"]
    st.caption(f"原库 {count(main['sessions_over_yuan'])} 个股票日至少出现一次较大偏差。"
               f"只用于定位问题，不得据此模拟成交 · {item['version'][:12]}")
    if distances := item.get("distances"):
        full = distances["plain"]
        st.caption(f"按每股均价复核全部差异，原库有 {count(full['one_fen'])} 个分钟偏离价格区间至少 1 分钱。"
                   f"按距最近边界的比例算，至少偏离 0.1% 的有 {count(full['tenth_percent'])} 个，"
                   f"至少偏离 1% 的有 {count(full['one_percent'])} 个，"
                   f"其中 {count(full['one_percent_small_amount'])} 个的整分钟金额差不超过 1 元。")
    if large := items.get("extremes"):
        st.caption(f"整分钟金额超出区间至少百万元的 {large['cases']} 条已逐条复核。"
                   f"iFinD 同时点也超出至少百万元的有 {large['million']} 条。"
                   f"未移动时间或改价 · {large['version'][:12]}")
    if review := items.get("units"):
        st.caption(f"量额未核的 {review['security_days']} 个股票日中，独立来源日值一致 {review['independent_daily_equal']} 个。"
                   f"与日成交笔数相比，普通分钟笔数合计相符 {review['counts_equal_plain']} 个，"
                   f"后复权相符 {review['counts_equal_post']} 个。保留量额空值 · {review['version'][:12]}")
    if recent := items.get("dayreview"):
        st.caption(f"{recent['through']} 两只争议股 · {count(recent['snapshots'])} 条快照。"
                   f"以相同标准核对 {recent['active']} 个有成交分钟，PandaData 超界 {recent['panda']} 个，"
                   f"iFinD 超界 {recent['ifind']} 个。两方可能重合，成交放行 {recent['eligible']} 个。")


def _added_history(snapshot):
    record = snapshot.get("history_review")
    if not record:
        return
    prices, stats, distances = (record["summary"][k] for k in ("prices", "plain", "distances"))
    section("新增历史分钟复核",
            f"{record['start']} 至 {record['through']} · 另核 {record['days']} 日 · {record['version'][:12]}")
    table = []
    for title, total, n, unit in (
        ("两种口径价格冲突去重", prices["security_days"], prices["price_conflicts"], "应有股票日"),
        ("成交额超界逾 1 元", stats["active"], stats["over_yuan"], "有成交分钟"),
        ("每股均价超界至少 1 分钱", stats["active"], distances["one_fen"], "有成交分钟"),
        ("量额单位待核", stats["total"], stats["unknown_units"], "原规则通过分钟"),
    ):
        table.append(dict(title=title, amount=count(n), denominator=count(total),
                          ratio=pct(n / total if total else None, 4), unit=unit))
    grid_table(table, [("title", "检查项"), ("amount", "异常"), ("denominator", "核对范围"),
                       ("ratio", "占比"), ("unit", "分母")])
    st.caption(f"较早已登记但未计入本次复核的日期还有 {record['registered_earlier']} 天。"
               "两种口径均查价格，量额只查普通分钟。分项可能重叠，保留隔离。"
               f"另存于 {_time(record['published_at'])}，刷新只核目录和凭证索引。")
    proof = snapshot.get("history_support")
    if proof and proof["parent"] == record.get("receipt"):
        st.caption(f"新增分钟跨源核对 · {proof['receipt']['sha256'][:12]}。"
                   f"{count(proof['conflicts'])} 个冲突中，{count(proof['daily_explained'])} 个有日线解释。"
                   f"逐分钟按原时间核对，{count(proof['matched'])} 个相符，"
                   f"{count(proof['disputed'])} 个仍有争议，另隔离 {count(proof['close'])} 个收盘冲突。"
                   f"争议中有 {count(proof['adjacent_pairs'])} 对相邻分钟的股数差额互抵。"
                   f"另有 {count(proof['same_side'])} 条在两家都同向超界至少百万元。未移动成交时间，未放行。")
        supplement = snapshot.get("history_supplement")
        if supplement:
            data = supplement["summary"]
            share = pct(data["over_yuan"] / data["active"] if data["active"] else None, 4)
            st.caption(f"新增普通分钟独立版 · {supplement['version'][:12]} · "
                       f"{count(data['decisions']['matched'])} 个证券日，{count(data['total'])} 条分钟记录。"
                       f"首笔前 {count(data['leading'])} 条四价留空，另存 {count(data['different_minutes'])} 条差异。"
                       f"有成交分钟里，金额超界逾 1 元的有 {count(data['over_yuan'])} / {count(data['active'])}"
                       f"（{share}）。仅供历史核对，不并入正式库，不用于模拟成交。")
        else:
            st.caption("暂无与本次跨源核对匹配的普通分钟观察版本。")
    else:
        st.caption("当前新增历史版本尚无可核对的跨源报告。")


def _signal_quality(snapshot):
    row = snapshot.get("signal_quality")
    if not row:
        return
    latest = row["latest"]
    section("候选与分钟异常的交集",
            f"{row['first']} 至 {latest['day']} · 信号当日 · {row['receipt']['sha256'][:12]}")
    table = []
    for label, key in (("全名单", "all"), ("指定板块非 ST", "board_non_st"),
                       ("研究候选", "candidates"), ("四组前六去重", "top_unique")):
        data = row["totals"][key]
        table.append(dict(name=label, n=count(data["security_days"]), price=count(data["price_conflicts"]),
                          unknown=count(data["units_missing"]), over=count(data["over_yuan"]),
                          active=count(data["active"]),
                          share=pct(data["over_yuan"] / data["active"] if data["active"] else None, 3)))
    grid_table(table, [("name", "口径"), ("n", "股票日"), ("price", "日价冲突"), ("unknown", "标准量额留空"),
                       ("over", "超界逾 1 元"), ("active", "有成交分钟"), ("share", "超界占比")])
    group = latest["groups"]["board_non_st"]
    st.caption(f"{latest['day']} 指定板块非 ST 共 {count(group['security_days'])} 只，"
               f"日价冲突 {count(group['price_conflicts'])} 只。"
               f"{count(group['active'])} 个量额可核的有成交分钟中，{count(group['over_yuan'])} 个超界逾 1 元。"
               "只核对信号当日重叠，次日资格另查。原有研究排名不变。")


def evidence(snapshot):
    _added_history(snapshot)
    _signal_quality(snapshot)
    register = snapshot.get("evidence") or {}
    items = register.get("items", {})
    valuation, lhb = snapshot.get("valuation"), snapshot.get("lhb")
    financial = snapshot.get("financial")
    if not items and not valuation and not lhb and not financial:
        return
    _bounds(items)
    section("历史补证与复核", "独立版本 · 不改变上方原登记，不作为盘前交易许可")
    rows = []

    def add(name, item, have, total, detail):
        rows.append(dict(name=name, through=item["through"], done=f"{have:,} / {total:,}",
                         gap=pct(1-have/total if total else None, 4), tip=detail, version=item["version"][:12]))

    if item := items.get("traded"):
        add("分钟异常", item, item["aggregated"], item["affected"],
            f"{item['days']} 日 · 日聚合有据，收盘冲突 {count(item['categories']['close_difference'])} 项")
    if item := items.get("resolution"):
        add("开盘异常日汇总", item, item["strict_daily_only"], item["openings"],
            f"其中 {count(item['integer_floor'])} 项核至整元，保留尾差 · 收盘 {count(item['close_quarantined'])} 项隔离")
    if item := items.get("intraday"):
        add("逐分钟对照", item, item["matching"], item["rows"],
            f"同标签匹配中新增 {count(item['new_match'])} · 另有分歧 {count(item['disputed'])}，"
            f"收盘隔离 {count(item['close'])}")
    if item := items.get("matched"):
        add("普通分钟独立版", item, item["decisions"]["matched"], item["decisions"]["matched"] + item["decisions"]["disputed"],
            f"仅新增开盘争议 · {count(item['rows'])} 条观察，未作成交准入")
    if item := items.get("boundary"):
        add("相邻分钟归属", item, item["confirmed_rejoins"], item["episodes"],
            f"{item['securities']} 个股票日 · 同源快照支持 iFinD {item['supports_ifind']} 对，保留分歧")
    if item := items.get("terminal"):
        add("15:00 金额核对", item, item["exact"], item["rows"],
            f"{item['shares']} 项股数吻合 · 非末笔 {count(item['other_minutes'])} 根尚有差异，整日隔离")
    if item := items.get("post"):
        add("后复权补证", item, item["accepted"]+item["suspended"], item["rows"],
            f"正常 {count(item['accepted'])}，停牌 {count(item['suspended'])}")
    if item := items.get("labels"):
        add("历史报价标签", item, item["valid"], item["rows"],
            f"{item['month']} · 5/10/20 日合计新增 {count(item['added'])}")
    if item := items.get("late"):
        add("后到复权证据", item, item["valid"], item["rows"],
            f"{_time(item['published_at'])} 再补 {count(item['added'])}，仍缺 {count(item['missing'])}")
    if item := items.get("notices"):
        add("定向公告线索", item, item["finance"] + item["status"], item["attempts"],
            f"更正 {item['finance']} 例，风险警示 {item['status']} 例 · {item['billed_notices']} 条，生效时间待核")
    if valuation:
        values = valuation["summary"]
        add("估值三项", valuation, values["present"], values["rows"],
            f"三项齐且回执及时 {count(values['before_cutoff'])} 个证券日")
    if financial:
        counts = financial["summary"]
        add("财务五项", financial, counts["joint_usable"], counts["rows"],
            f"仅供复算 {count(counts['joint_candidate'])} · 更正明细截至 {counts['correction_last_observed']['detail']}")
    if lhb:
        values = lhb["summary"]
        add("龙虎榜", lhb, values["rows"]-values["unresolved"], values["rows"],
            f"未决 {count(values['unresolved'])} 起 · 有可用时刻 {count(values['available_at'])} 起")
    grid_table(rows, [("name", "补证对象"), ("through", "截至"), ("done", "已核 / 范围"),
                      ("gap", "未核比例"), ("tip", "边界"), ("version", "版本")])
    st.caption("分钟异常按原快照的异常证券日计。逐分钟对照和末笔是同一组异常的分项，不能相加。"
               "后复权补证与原登记有重叠。"
               "报价收益未扣交易费用，未证明能成交。龙虎榜事件核对不代表席位信息当时已公布。")
