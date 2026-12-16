"""Read-only minute bar coverage and price inspection for one indexed partition."""

import json
from decimal import Decimal
import warnings
import pandas as pd
import streamlit as st
from quant_core.workbench_api import DuckDBError
from quant_core.data_api import read_minute

from quant_core.minute_catalog import DERIVED, DERIVED_LABEL, derived_partitions, partitions, read_rows
from quant_core.minute_job import START, END, job_folder
from quant_core.minute_evidence import billing_today
from quant_core.minute_preferred import PREFERRED
from quant_core.minute_review import reviewed_rows, timeout_groups
from quant_core.minute_source import KIND
from quant_core.ifind_auction_job import job_path as auction_job_path
from quant_core.auction_gap_review import folder as gap_review_folder
from quant_core.auction_enterprise_publish import folder as enterprise_review_folder
from quant_core.auction_screen_review import folder as screen_review_folder
from quant_core.opening_auction import KIND as AUCTION_KIND, provisional_count, read_auction, releases as auction_releases
from quant_core.workbench.coverage import provisional_on_day
from ui.navigation import within_page
from quant_core.infra.publication import PublicationReader


REASONS = {
    "accepted": "价格通过",
    "suspended_zero_bars": "停牌，返回零成交占位",
    "suspended_no_rows": "停牌，无分钟行",
    "vendor_no_rows": "供应商无记录",
    "identity_warning": "证券身份待核",
    "request_failed": "请求失败",
    "invalid_source_schema": "返回字段异常",
    "wrong_request_membership": "回包超出请求名单或日期",
    "duplicate_or_invalid_timestamp": "分钟重复或时间无效",
    "unexpected_session": "不在已核时段",
    "incomplete_session": "分钟数不足",
    "invalid_bar_values": "价格或量额异常",
    "suspended_activity_conflict": "停牌与分钟成交冲突",
    "zero_activity_unconfirmed": "整日零成交，盘面待核",
    "daily_ohlc_unavailable": "日线对照不足",
    "daily_price_difference": "分钟汇总与日线有差异",
    "frozen_post_unavailable": "冻结后复权日线不足",
    "frozen_post_difference": "后复权与冻结日线尺度有差异",
}

IFIND_DIFFERENCES = {
    "traded_minute_prices": "有成交分钟的价格",
    "minute_activity": "有无成交",
    "minute_volume": "分钟成交量",
    "minute_amount": "分钟成交额",
    "daily_amount": "全天成交额",
    "ifind_minutes_vs_daily_ohlc": "iFinD 分钟汇总与其日线四价",
}


def ifind_checks(settings, reader, selected, manifest):
    pointer = settings.reports / KIND / "opening_review" / "ifind" / "current.json"
    if not pointer.is_file():
        return {}
    release = reader.json(json.loads(pointer.read_bytes()))
    report = reader.json(release["comparison"])
    parent = manifest["inputs"].get("opening_review", {}).get("parent", selected["ref"])
    for group in report["days"]:
        if (group["day"], group["parent"]) != (selected["day"], parent):
            continue
        records = {r["stock_code"]: r for r in group["records"]}
        accepted = sum(not r["reasons"] for r in records.values())
        if accepted and release["partitions"].get(selected["day"]) != selected["ref"]:
            return {}
        preferred = sum(r.get("quote_source") == "iFinD" for r in records.values())
        policy = f"其中 {preferred} 只采用 iFinD 价量额和 PandaData 笔数。" if preferred else ""
        st.caption(f"iFinD 开盘复核 · {len(records)} 只股票中，{accepted} 只已正式收录，"
                   f"{len(records)-accepted} 只待收录。{policy}")
        return records
    return {}


def show_disputed_minute(reader, external, day, code):
    evidence = reader.json(external["dispute_review"])
    case, = [c for c in evidence["cases"] if (c["day"], c["stock_code"]) == (day, code)]
    if case["raw"] != external["raw"] or case["decision"] != external["dispute_decision"]:
        raise ValueError("dispute_evidence_does_not_match")
    first = case["first_price"]
    with st.expander("分钟价与日线四价对照", expanded=True):
        st.write(f"至少一方有成交时，首次分钟价差在 {first['time']}。")
        labels = ["开", "高", "低", "收"]
        rows = [(f"PandaData 分钟 {first['time']}", first["panda"]), (f"iFinD 分钟 {first['time']}", first["ifind"]),
                ("PandaData 普通日线", case["panda_daily"]), ("iFinD 普通日线", case["ifind_daily"]),
                ("PandaData 有成交分钟合成日线", case["panda_aggregate"]), ("iFinD 有成交分钟合成日线", case["ifind_aggregate"])]
        st.table(pd.DataFrame([[name, *(f"{v:.2f}" for v in values)] for name, values in rows],
                              columns=["来源", *labels]).set_index("来源"))
        if case["decision"] == "accepted_open_snapshot":
            snap = case["opening_snapshot"]
            st.caption(f"iFinD {snap['time'][11:]} 快照确认首个成交分钟的开、高、低、收，"
                       f"截至该时点累计 {snap['volume']:,} 股、{snap['amount']:,.2f} 元。已按 PandaData 原值收录。")
            proof = case["full_day_snapshot_amount"]
            if proof:
                st.caption(f"240 个分钟终点的累计股数均与快照吻合。累计额最大相差 {proof['max_gap_cents']} 分，"
                           f"收盘金额同为 {proof['day_snapshot_cny']:,.2f} 元。")
        else:
            preferred = external.get("quote_source") == "iFinD"
            first_volume = case["first_quantity_difference"]
            st.caption(f"分钟成交股数首次出现差异在 {first_volume}。")
            if case["decision"] == "withheld_snapshot_timing":
                change = next(b for b in case["boundaries"] if b["supports_ifind"])
                snap = change["snapshot"]
                st.caption(f"{snap['time'][11:]} 的快照已累计 {snap['volume']:,} 股，"
                           f"PandaData 到 {change['time']} 累计 {change['panda_cumulative']:,} 股。")
            else:
                st.caption("当日缺少秒级快照，相邻分钟成交量合计相符。")
            if preferred:
                st.caption("按指定来源收录。价量额取 iFinD，成交笔数沿用 PandaData 的分钟时间。")
        records = []
        for b in case["bars"]:
            record = {"分钟": b["time"]}
            for key, name in (("panda", "PandaData"), ("ifind", "iFinD")):
                record.update({f"{name}{label}": v for label, v in zip(labels, b[key])})
                record[f"{name}成交股数"] = b[key + "_volume"]
                record[f"{name}成交额"] = b[key + "_amount"]
            record["PandaData成交笔数"] = b["panda_trades"]
            records.append(record)
        st.download_button("下载两家 240 分钟对照", pd.DataFrame(records).to_csv(index=False).encode("utf-8-sig"),
                           file_name=f"{day}_{code}_分钟对照.csv", mime="text/csv", on_click="ignore")


def _minute_price_preview(reader, partition, table, symbol=None):
    day = partition["day"]
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message=r"read_minute\(", category=UserWarning)
        frame = read_minute(reader.settings, day_from=day, day_to=day, adjustment=table,
                            symbol=symbol, limit=240 if symbol else 20)
    if frame.attrs["release_sha256_by_day"].get(day) != partition["ref"]["sha256"]:
        raise ValueError("minute_preview_release_changed")
    scope = symbol or "全市场预览"
    st.caption(f"{scope} · 已显示 {len(frame):,} / {frame.attrs['total_rows']:,} 根分钟线")
    if not symbol and not frame.empty:
        labels = {"stock_code": "股票代码", "bar_time": "分钟", "open": "开", "high": "高", "low": "低", "close": "收"}
        st.dataframe(frame[list(labels)].rename(columns=labels), hide_index=True)
    return frame


def _minute_symbol(day, adjustment):
    auction = adjustment == "auction"
    symbol = st.text_input(
        "竞价证券代码" if auction else "分钟证券代码",
        value=st.query_params.get("minute_symbol", ""),
        placeholder="输入完整代码，留空显示前 20 只" if auction else "例如 000001.SZ",
        key="auction_symbol" if auction else "minute_quality_symbol",
    ).strip().upper()
    if st.query_params.get("view") == "minute":
        within_page(minute_day=day, minute_adjustment=adjustment, minute_symbol=symbol)
    return symbol


def show_derived_prices(reader, derived, original):
    record = reader.json(derived["ref"])
    if (record["inputs"]["source"] != original["ref"] or record["version"] != derived["version"]
            or record["trade_date"] != original["day"] or record["adjustment"] != DERIVED):
        raise ValueError("minute_derived_index_version_mismatch")
    stats = record["statistics"]
    st.markdown(f"**推算后复权 · {stats['securities']:,} 只股票**　可查 {stats['rows']:,} 根分钟线")
    st.write(f"四价均可唯一确定 {stats['unique_ohlc_bars']:,} 根，至少一价为估算 {stats['other_bars']:,} 根。")
    st.caption(f"按每个开、高、低、收分别标记，可唯一确定 {stats['unique_prices']:,} 项，估算 {stats['estimated_prices']:,} 项。"
               f"当日 {stats['excluded_suspended']:,} 只停牌。")
    st.caption("因子取自当日收盘后的日线四价。“可唯一确定”以同股当日使用同一乘数、价格取至四位小数为前提。")
    symbol = _minute_symbol(original["day"], DERIVED)
    frame = _minute_price_preview(reader, derived, DERIVED, symbol or None)
    if symbol:
        if not frame.empty:
            st.write(f"{symbol} · 推算后复权 · {len(frame)} 根")
            bounds = st.checkbox("显示每个价格的上下界", key="minute_derived_bounds")
            display = {"分钟": frame["bar_time"]}
            formats = {}
            for field, label in (("open", "开"), ("high", "高"), ("low", "低"), ("close", "收")):
                display[label] = frame[field].astype(float)
                formats[label] = st.column_config.NumberColumn(format="%.4f")
                display[label+"标记"] = frame[field+"_is_unique"].map({True:"可唯一确定", False:"估算"})
                if bounds:
                    for suffix, text in (("_lower","下界"),("_upper","上界")):
                        display[label+text] = frame[field+suffix].astype(float)
                        formats[label+text] = st.column_config.NumberColumn(format="%.4f")
            st.dataframe(pd.DataFrame(display), hide_index=True, column_config=formats)
        else:
            coverage = read_rows(reader, original["ref"], "coverage", symbol=symbol, adjustment="plain", limit=1)
            if coverage:
                st.info(f"该证券当日没有推算价格。普通线覆盖记录为“{REASONS.get(coverage[0]['status'], coverage[0]['status'])}”。")
            else:
                st.info("该代码不在所选交易日的冻结名单。")
    st.caption("推算版本 " + derived["version"])


def show_vendor_sample(settings, reader):
    pointer = settings.reports / KIND / "ifind_random_sample" / "v1" / "current.json"
    if not pointer.is_file():
        return
    sample = reader.json(json.loads(pointer.read_bytes()))
    with st.expander("PandaData 与 iFinD 的抽样差异"):
        random = sample["summary"]["random"]
        prior = sample["summary"]["opening"]
        plain = sample["same_label"]["random"]["metrics"]["price_or_volume"]
        aligned = random["metrics"]["price_or_volume"]
        st.write(f"{sample['period'][0]} 至 {sample['period'][1]}，每个交易日从沪深各抽两只。"
                 f"新抽 {random['selected']} 个股票交易日，{random['comparable']} 项可完整对照。")
        st.write(f"直接按分钟标签比较，{plain['days']} 项的四价或股数有差异。"
                 f"把 iFinD 单列的 09:30 开盘记录合入 09:31 后，仍有 {aligned['days']} 项。")
        table = []
        for k in ("price_or_volume","price","volume","cash_over","material","cash_raw","empty_price"):
            v = random["metrics"][k]
            table.append({"差异口径":sample["metrics"][k], "新样本证券日":f"{v['days']}/{random['comparable']}",
                          "加权证券日占比":f"{v['day_rate']:.2%}",
                          "新样本分钟":f"{v['minutes']:,}/{random['minutes']:,}",
                          "开盘异常组证券日":f"{prior['metrics'][k]['days']}/{prior['comparable']}"})
        st.table(pd.DataFrame(table).set_index("差异口径"))
        st.caption("一个股票交易日有一分钟不同即计一次。加权占比按各交易日、交易所的实际证券日数量估计。"
                   "逐分钟成交笔数仅 PandaData 提供，iFinD 可核对全天合计。")
        fields=["group","day","stock_code","valid","price_or_volume","price","volume","cash_over","cash_raw","daily_count_delta"]
        frame=pd.DataFrame(sample["rows"])[fields].rename(columns={"group":"样本组","day":"日期","stock_code":"证券代码",
                 "valid":"可比","price_or_volume":"四价或股数差异分钟","price":"四价差异分钟","volume":"股数差异分钟",
                 "cash_over":"金额差超1元分钟","cash_raw":"原始金额差异分钟","daily_count_delta":"全天笔数差"})
        st.download_button("下载抽样逐股结果",frame.to_csv(index=False).encode("utf-8-sig"),
                           file_name="普通分钟行情抽样对照.csv", mime="text/csv",on_click="ignore")


AUCTION_LABEL = "开盘集合竞价"
AUCTION_STATUS = {
    "traded": "有成交，价格已核对", "no_trade": "零成交", "missing_security": "来源未返回该股票",
    "missing_value": "来源字段缺失", "invalid_pair": "量额异常", "identity_unverified": "证券身份待核",
    "daily_turnover_conflict": "与日线成交量额或停牌状态冲突", "daily_price_conflict": "与日线开盘价有差异",
    "price_unverified": "竞价成交价待核",
    "preview_precision_unverified": "小查询量额精度待核",
    "screen_amount_unverified": "选股金额与开盘价待核",
    "screen_volume_conflict": "选股股数与其他行情回包有差异",
    "screen_only_unconfirmed": "仅智能选股报数，竞价股数待核",
    "screen_provisional": "智能选股·待核",
    "source_conflict": "同类回包数值冲突",
    "suspended_missing_auction": "全天停牌，竞价字段为空",
    "historical_code_auction_unconfirmed": "回包使用后续代码，历史当日竞价值待核",
}

AUCTION_AMOUNT_BASIS = {
    "provider_reported": "供应商原值", "shares_times_unadjusted_open": "按开盘价计算",
    "reported_zero": "来源明确为零", "zero_from_reported_volume": "竞价股数为零，金额计零",
}

AUCTION_CHANNEL = {
    "formal":"原已发布记录","basic_data_service":"基础数据","stock_mcp_csv":"企业精确导出",
    "date_sequence":"日期序列","snap_shot":"开盘前快照","high_frequency":"09:30 行情",
    "stock_mcp_named":"企业点名小查询","stock_mcp_preview":"企业点名小查询",
    "stock_mcp_interval_preview":"企业区间查询","smart_stock_picking":"智能选股",
    "stock_mcp_named_review":"企业小查询复核",
}

REVIEW_LABELS = {
    "corroborated_zero": "两条行情回包均明确报零",
    "named_zero": "点名回包报零股、零元",
    "positive_agrees": "点名股数与智能选股一致",
    "positive_revised": "按核准的点名股数收录",
    "competing_dedicated": "两个专用行情结果有分歧，仍待核",
    "blank": "点名回包缺字段，仍待核",
    "unverified": "点名回包未通过精度或日线核对",
}

FREE_REVIEW_LABELS = {
    "zero": "专用竞价字段报零股", "positive_agrees": "专用竞价股数与智能选股一致",
    "positive_revised": "采用专用竞价字段核准的股数", "blank": "专用竞价字段为空",
    "missing_code": "专用接口未返回该证券", "missing_field": "回包缺竞价股数字段",
    "invalid": "来源股数无效", "dedicated_conflict": "专用来源有分歧",
    "daily_or_identity_unverified": "日线或证券身份待核",
}


def auction_table(settings, release, symbol):
    rows = read_auction(settings, release["ref"], symbol, limit=1 if symbol else 20,
                        screen_ref=release.get("screen_ref"))
    if not rows:
        st.info("当天的竞价名单中没有这个代码。")
        return
    display = []
    for row in rows:
        price, shares, amount = (row[k] for k in ("auction_price", "auction_volume_shares", "auction_amount_cny"))
        item = {"显示时间": "09:30", "记录类型": AUCTION_LABEL, "交易日": str(row["trade_date"]),
                        "证券代码": row["stock_code"], "竞价成交价（元）": "—" if price is None else f"{price:,.2f}",
                        "竞价成交股数": "—" if shares is None else f"{shares:,}",
                        "竞价成交额（元）": "—" if amount is None else f"{amount:,.2f}",
                        "量额来源": " · ".join(filter(None,(row["source"],AUCTION_CHANNEL.get(row.get("source_channel"))))),
                        "金额依据": AUCTION_AMOUNT_BASIS.get(row["amount_basis"], "—"),
                        "状态": AUCTION_STATUS[row["status"]]}
        if row.get("named_review_outcome"):
            item["小成交量复核"] = REVIEW_LABELS[row["named_review_outcome"]]
        if row.get("free_review_outcome"):
            item["旧账号竞价股数复核"] = FREE_REVIEW_LABELS[row["free_review_outcome"]]
        if row.get("screen_amount_differs"):
            item["金额核对"] = "智能选股原报金额与计算金额有差异"
        display.append(item)
    st.table(pd.DataFrame(display).set_index("显示时间"))
    shown=[r for r in rows if r.get("screen_volume_as_reported") is not None and (
        r["status"] not in {"traded","no_trade"} or
        (r["auction_volume_shares"] is not None and
         Decimal(r["screen_volume_as_reported"]) != r["auction_volume_shares"]))]
    if shown:
        with st.expander("查看智能选股原始报价"):
            st.table(pd.DataFrame([{"证券代码":r["stock_code"],"智能选股报股数":r["screen_volume_as_reported"],
                                    "智能选股报金额（元）":r["screen_amount_as_reported"]} for r in shown]))
    st.caption("09:30 是竞价记录的展示标签。普通 09:31 分钟通常已含竞价成交，计算全天总量只累加普通分钟线。")


def _minute_publication_history(settings, reader, entries, auctions):
    """全期发布记录与供应商抽样只在打开专题记录时加载。"""
    folder = job_folder(settings, START, END, 512)
    target = folder / "plan.json"
    total = ""
    if target.is_file():
        total = f" / {len(reader.json(json.loads(target.read_bytes()))['days']):,}"
    if entries:
        st.caption(f"分钟线已登记 {len(entries):,}{total} 个交易日 · {entries[-1]['day']} 至 {entries[0]['day']}")
    if auctions:
        state = auction_job_path(settings) / "run.json"
        job = json.loads(state.read_bytes()) if state.is_file() else {}
        mcp_job = settings.reports / AUCTION_KIND / "jobs" / "mcp_20130104_20261127"
        st.caption(f"iFinD 开盘集合竞价已登记 {len(auctions):,} 个交易日。")
        formal_file=mcp_job/"preview"/"recent_publication"/"published_latest.json"
        if formal_file.is_file():
            formal_ref = json.loads(formal_file.read_bytes())["ref"]
            formal=reader.json(formal_ref)
            screen_ref=next(iter(auctions.values()),{}).get("screen_ref")
            provisional=0
            if screen_ref:
                screen=reader.json(screen_ref)
                provisional=(screen["added"] if screen["base"]==formal_ref else
                             provisional_count(settings,formal["first"],formal["last"]))
            st.caption(f"{formal['first']} 至 {formal['last']} 已发布 {formal['sessions']:,} 个交易日。"
                       f"已核准量额 {formal['usable']:,} 项，含已核准零成交 {formal['statuses'].get('no_trade',0):,} 项。"
                       f"智能选股暂采待核 {provisional:,} 项，合计可查 {formal['usable']+provisional:,} / {formal['expected']:,} 项。")
            enterprise_dir = enterprise_review_folder(settings)
            enterprise_file = enterprise_dir / "acceptance_latest.json"
            enterprise_base = None
            if enterprise_file.is_file():
                accepted = reader.json(json.loads(enterprise_file.read_bytes()))
                if accepted["acceptance"] == formal_ref:
                    enterprise_base = accepted["base"]
                    st.caption(f"企业账号本轮已从正式表读回 {accepted['cumulative']:,} 个新增股票交易日。")
            stock_progress = enterprise_dir / "stock_progress.json"
            stock_plan = enterprise_dir / "by_stock_plan.json"
            if stock_plan.is_file() and stock_progress.is_file():
                plan = reader.json(json.loads(stock_plan.read_bytes()))
                progress = json.loads(stock_progress.read_bytes())
                groups = progress["groups"]
                if (plan["base"] in (formal_ref, enterprise_base) and
                    sum(x["stocks"] for x in groups) == plan["stocks"] and
                    sum(x["target"] for x in groups) == plan["target"]):
                    exported = [x for x in groups if x["state"] in ("exported", "partial_csv")]
                    files = sum(x["files"] for x in exported)
                    shares = sum(x["numeric"] for x in exported)
                    note = " 当天的 CSV 下载额度已用完。" if progress["status"] == "daily_csv_quota" else ""
                    st.caption(f"按股导出已取得 {files:,} / {plan['stocks']:,} 份 CSV，"
                               f"其中 {shares:,} 个待核股票交易日返回了竞价股数。{note}")
            named_plan = enterprise_dir / "named_gap_plan.json"
            named_progress = enterprise_dir / "named_gap_progress.json"
            if named_plan.is_file() and named_progress.is_file():
                named = reader.json(json.loads(named_plan.read_bytes()))
                if named["base"] in (formal_ref, enterprise_base):
                    progress = json.loads(named_progress.read_bytes())
                    confirmed = sum(group["exact"] for group in progress["states"])
                    label = {"ready_for_named_login":"等待企业账号登录", "collecting":"采集中",
                             "draining":"正在保存已发请求的回包", "finished":"本轮已结束",
                             "review_remaining":"本轮已结束，部分请求待复核",
                             "stopped_by_user":"已按要求停止",
                             "credential_rejected":"等待有效企业凭据",
                             "initialization_failed":"账号连接待恢复"}.get(progress["status"], "采集已暂停")
                    st.caption(f"按缺口点名小查询 · {label}。待查名单 {named['queued']:,} 项，"
                               f"小查询已取得精确股数 {confirmed:,} 项。"
                               f"另有 {named['cached']:,} 项复用先前回包。")
            sample_file = screen_review_folder(settings) / "acceptance_latest.json"
            if sample_file.is_file():
                sample = reader.json(json.loads(sample_file.read_bytes()))
                if sample["acceptance"] in (formal_ref, enterprise_base):
                    score = sample["agreement"]["total"]
                    st.caption(f"智能选股竞价复核已查 {sample['target']:,} 项，正式收录 "
                               f"{sample['added']:,} 项，仍待核 {sample['pending']:,} 项。")
                    if score["compared"]:
                        st.caption(f"在 {score['compared']:,} 项可比数据中，智能选股对有无成交的判断"
                                   f"与专用行情一致率为 {score['same_activity']/score['compared']:.2%}，"
                                   f"股数完全一致率为 {score['same_shares']/score['compared']:.2%}。"
                                   f"选股报正、专用行情报零 {score['false_positive']:,} 项，"
                                   f"选股报零、专用行情报正 {score['false_negative']:,} 项。")
            gap_file = gap_review_folder(settings) / "acceptance_latest.json"
            if gap_file.is_file():
                result = reader.json(json.loads(gap_file.read_bytes()))
                if result["acceptance"] == formal_ref:
                    zero = sum(group.get("no_trade", 0) for group in result["groups"].values())
                    st.caption(f"iFinD 专项复核已从正式表读回 {result['checked']:,} 项，"
                               f"其中 {result['added'] - zero:,} 项有成交，{zero:,} 项为零成交，"
                               f"{len(result['pending']):,} 项仍待核。")
        review_file = formal_file.parent / "zero_review" / "progress.json"
        if review_file.is_file():
            review = json.loads(review_file.read_bytes())
            stamp = pd.Timestamp(review['updated']).tz_convert('Asia/Shanghai').strftime('%m-%d %H:%M')
            zero = review['counts'].get('raw_zero', 0)
            st.caption(f"智能选股报 1 至 10,000 股的复核 · 截至 {stamp}，"
                       f"{review['answered']:,} / {review['target']:,} 个股票交易日收到点名答复，"
                       f"其中 {zero:,} 项原始答复为零股、零元。")
            acceptance_file = review_file.with_name("acceptance_latest.json")
            if acceptance_file.is_file():
                checked = reader.json(json.loads(acceptance_file.read_bytes()))
                st.caption(f"此轮正式收录新增 {checked['new_zero']:,} 项零成交和 "
                           f"{checked['new_positive']:,} 项有成交。其余待核项仍可查看智能选股原始报价。")
        free_dir = review_file.parent / "free_20211201_20261130"
        free_status = free_dir / "progress.json"
        if free_status.is_file():
            free = json.loads(free_status.read_bytes())
            st.caption(f"旧 iFinD 账号五年内低成交量复核 · 已查 {free['checked']:,} / {free['target']:,} 项，"
                       f"专用竞价字段报零 {free['zero']:,} 项，有成交 {free['positive']:,} 项，"
                       f"已查仍缺有效股数 {free['unresolved']:,} 项。")
            free_accepted = free_dir / "acceptance_latest.json"
            if free_accepted.is_file():
                free_result = reader.json(json.loads(free_accepted.read_bytes()))
                st.caption(f"旧账号本轮已正式收录 {free_result['new_zero']:,} 项零成交和 "
                           f"{free_result['new_positive']:,} 项有成交。有成交记录的金额按竞价股数乘当日普通开盘价计算。")
        small_file = mcp_job / "preview" / "progress.json"
        if small_file.is_file():
            small = json.loads(small_file.read_bytes())
            at = pd.Timestamp(small["updated"]).tz_convert("Asia/Shanghai").strftime("%m-%d %H:%M")
            st.caption(f"正式版小查询截至 {at} 新核准 {small['new_numeric']:,} 个股票交易日。")
        audit_file = mcp_job / "preview" / "coverage.json"
        union_file = mcp_job / "preview" / "union_latest.json"
        if union_file.is_file():
            union = reader.json(json.loads(union_file.read_bytes())["ref"])
            totals = union["total"]
            at = pd.Timestamp(union["started"]).tz_convert("Asia/Shanghai").strftime("%m-%d %H:%M")
            st.caption(f"{at} 多来源竞价原包去重（含待核） · 股数已有 {totals['volume']:,} "
                       f"（{totals['volume_pct']:.2f}%） · 股数和金额齐全 {totals['both']:,} / "
                       f"{totals['expected']:,} 个股票交易日（{totals['both_pct']:.2f}%）。")
            capture_file = mcp_job / "preview" / "raw_first" / "progress.json"
            if capture_file.is_file():
                capture = json.loads(capture_file.read_bytes())
                if capture.get("selection") == "all_source_missing_pairs":
                    stamp = pd.Timestamp(capture["updated"]).tz_convert("Asia/Shanghai").strftime("%m-%d %H:%M")
                    if capture.get("priority") == "newest_to_2020":
                        paired, scope = capture["recent_paired"], capture["recent_target"]
                        through = capture["scope_end"]
                        notice = ""
                        extension = capture_file.with_name("today_small.json")
                        if extension.is_file():
                            extra = json.loads(extension.read_bytes())
                            if extra["day"] > through:
                                scope += extra["expected"]
                                paired += extra["with_both"]
                                through = extra["day"]
                                stamp = max(pd.Timestamp(capture["updated"]), pd.Timestamp(extra["updated"])).tz_convert(
                                    "Asia/Shanghai"
                                ).strftime("%m-%d %H:%M")
                        final_file = capture_file.with_name("named_pass_latest.json")
                        if final_file.is_file():
                            done = reader.json(json.loads(final_file.read_bytes())["ref"])
                            counts = done["total"]
                            if (done["all_missing_keys_addressed"] and counts.get("still_missing_without_new_attempt") == 0
                                    and done["scope_end"] == through
                                    and done["gap_plan"] == capture["gap_plan"] and counts["target"] == scope):
                                paired = counts["with_both"]
                                stamp = pd.Timestamp(done["checked"]).tz_convert("Asia/Shanghai").strftime("%m-%d %H:%M")
                                notice = (f" 本轮缺项已全部点名查询，补回 {counts['new_pairs']:,} 条。"
                                          "这里统计原包中同时有股数和金额的记录。")
                        st.caption(f"{stamp} 企业小查询按股票和交易日只补缺项，从 "
                                   f"{through} 往回补到 2020 年初。这段已取得量额 "
                                   f"{paired:,} / {scope:,}（{paired / scope:.2%}），还缺 {scope - paired:,}。{notice}")
                        status_file = capture_file.with_name("recent_missing_by_trading_status_latest.json")
                        if status_file.is_file():
                            daily = reader.json(json.loads(status_file.read_bytes())["ref"])
                            if daily["gap_plan"] == capture["gap_plan"] and daily["target"] == scope:
                                counts = daily["by_status"]
                                halted = sum(group.get("halted", 0) for group in counts.values())
                                pending = counts.get("not_yet_requested_this_pass", {}).get("traded", 0)
                                queried = sum(group.get("traded", 0) for group in counts.values()) - pending
                                other = daily["missing"] - halted - pending - queried
                                residual = f" 另有 {other:,} 条日线交易状态需单独核对。" if other else ""
                                checked = pd.Timestamp(daily["checked"]).tz_convert("Asia/Shanghai").strftime("%m-%d %H:%M")
                                st.caption(f"{checked} 按日线核对剩余缺口，停牌且全天零成交 {halted:,} 条。"
                                           f"当天有成交的股票中，本轮已查仍缺 {queried:,} 条，待查 {pending:,} 条。{residual}")
                    else:
                        st.caption(f"{stamp} 企业小查询按股票和交易日只补缺项。切换后新增 "
                                   f"{capture['numeric_since_switch']:,} 个量额齐全的股票交易日，等待正式核验。")
        elif audit_file.is_file():
            coverage = reader.json(json.loads(audit_file.read_bytes()))
            totals = coverage["counts"]
            at = pd.Timestamp(coverage["checked_at"]).tz_convert("Asia/Shanghai").strftime("%m-%d %H:%M")
            st.caption(f"{at} 全库去重核算 · 有量额 {totals['distinct_pairs']:,} / "
                       f"{totals['expected']:,} 个股票交易日（{coverage['coverage_percent']:.2f}%）")
        if job.get("phase") == "waiting_quota":
            resume = pd.Timestamp(job["resume_at"]).strftime("%Y-%m-%d %H:%M")
            st.caption(f"基础数据接口等待月额度，预计北京时间 {resume} 续采。")
    show_vendor_sample(settings, reader)
    try:
        billing = billing_today(settings)
        for key, label in (("stock_minute", "分钟"), ("stock_daily", "日线")):
            if key in billing["modules"]:
                usage = billing["modules"][key]
                st.caption(f"今日{label}模块 · {usage['transfers']:,} 次 · "
                           f"实收 {usage['response_gib']:.2f} / {usage['budget_bytes']/1024**3:g} GiB")
                if key == "stock_minute":
                    st.caption(f"分钟未结预留 {usage['unfinished_transfers']:,} 笔"
                               f"（{usage['unfinished_reserved_bytes']/1024**2:,.1f} MiB） · "
                               f"已按实收结算的超时请求 {usage['settled_timeouts']:,} 笔 · "
                               f"账户与模块共同可用 {usage['remaining_bytes']/1024**3:.2f} GiB")
        if billing.get("unclassified_transfers"):
            st.caption(f"另有 {billing['unclassified_transfers']:,} 次历史请求待归属，额度控制仍计入这些请求。")
    except (OSError, DuckDBError):
        st.caption("当日额度台账暂不可读。")
    if (folder / "run.json").is_file():
        activity = json.loads((folder / "run.json").read_bytes())
        if activity["phase"] == "waiting_quota":
            resume = (
                pd.Timestamp(activity["resume_at"]).tz_convert("Asia/Shanghai").strftime("%m-%d %H:%M")
            )
            name = {"stock_minute": "分钟", "stock_daily": "日线", "other": "其他"}.get(activity.get("quota_module"), "原计量")
            st.caption(f"正在等待{name}额度，预计北京时间 {resume} 复查。")
        elif activity["phase"] == "waiting_for_close":
            st.caption(f"历史分钟补库等待盘后更新 · {activity.get('day') or '交易日待核'} · "
                       + "、".join(activity.get("pending", [])))
        elif activity["phase"] == "fetching":
            price_kind = {"get_stock_min": "普通", "get_stock_min_post": "后复权"}.get(activity.get("method"), "行情")
            stamp = pd.Timestamp(activity["updated_at"]).tz_convert("Asia/Shanghai").strftime("%H:%M:%S")
            st.caption(f"最近采集记录 {stamp} · {activity['day']} {price_kind} · 第 {activity['group']} / {activity['groups']} 批")
        elif activity["phase"] == "paused":
            st.caption("上一次历史补库已暂停，已验收的分钟分区可继续查询。")
        elif activity["phase"] == "needs_review":
            st.warning(f"历史补库待核 · {activity.get('day', '')} · {activity.get('category', '')}")
        elif activity["phase"] == "interrupted":
            st.warning(f"回补中断 · {activity.get('day', '')} · {activity.get('category', '')}")


def minute_quality(settings, *, selected_day=None):
    st.subheader("沪深 A 股 1 分钟行情")
    try:
        reader = PublicationReader(settings)
        initial = st.query_params.get("minute_day")
        adjustment = st.query_params.get("minute_adjustment")
        if selected_day is None:
            entries = partitions(settings, "1900-01-01", "2199-12-31")
            auctions = auction_releases(settings)
            dates = {p["day"] for p in entries}
            if st.query_params.get("view") == "minute" or adjustment == "auction":
                dates.update(auctions)
            dates = sorted(dates, reverse=True)
            if not dates:
                st.info("当前查询范围尚无已登记的交易日。")
                return
            if entries:
                st.caption(f"分钟线共登记 {len(entries):,} 个交易日 · {entries[-1]['day']} 至 {entries[0]['day']}"
                           f" · 开盘集合竞价 {len(auctions):,} 个交易日")
            with st.expander("跨来源抽样与历次采集记录", on_change="rerun", key="minute_publication_history") as history:
                if history.open:
                    _minute_publication_history(settings, reader, [p for p in entries if START <= p["day"] <= END], auctions)
            if initial and initial not in dates:
                st.info(f"{initial} 尚无已登记的分钟或竞价分区。")
                return
            day = st.selectbox("分钟交易日", dates, index=dates.index(initial) if initial else 0,
                               key="minute_quality_day")
        else:
            day = selected_day
            entries = partitions(settings, day, day)
            auctions = auction_releases(settings, day, day)
            legacy_auction = day == initial and adjustment == "auction" and day in auctions
            if not entries and not legacy_auction:
                st.info(f"{day} 尚无已发布的 1 分钟行情。")
                return
            st.caption(f"所选交易日 · {day}")
            with st.expander("跨来源抽样与历次采集记录", on_change="rerun", key="minute_publication_history") as history:
                if history.open:
                    _minute_publication_history(settings, reader, partitions(settings, START, END), auction_releases(settings))
        selected = next((p for p in entries if p["day"] == day), None)
        requested = adjustment if day == initial else None
        if selected_day is None:
            if st.query_params.get("view") == "minute":
                requested = adjustment
            else:
                requested = st.session_state.get("_minute_basis")
        _minute_day(settings, reader, day, selected, auctions, requested, remember_basis=selected_day is None)
    except (DuckDBError, OSError, ValueError, KeyError):
        st.warning("所选分钟库或发布文件暂时无法核对，请重试或查看本机回补台账。")


def _minute_day(settings, reader, day, selected, auctions, requested, *, remember_basis=False):
    derived = derived_partitions(settings, day, day) if selected else []
    choices = (["普通", "后复权"] if selected else []) + ([DERIVED_LABEL] if derived else [])
    if day in auctions:
        choices.append(AUCTION_LABEL)
    labels = {"plain": "普通", "post": "后复权", DERIVED: DERIVED_LABEL, "auction": AUCTION_LABEL}
    requested_label = labels.get(requested) if requested else choices[0]
    adj = st.radio("分钟价格口径", choices, index=choices.index(requested_label) if requested_label in choices else None,
                   horizontal=True, key=f"minute_quality_adjustment_{day}")
    if adj is None:
        reason = f"{day} 当前未提供「{requested_label}」" if requested_label else "无法识别链接中的价格口径"
        st.info(f"{reason}。请选择上方可用口径。")
        if st.query_params.get("view") == "minute":
            within_page(minute_day=day, minute_adjustment=requested)
        return
    if remember_basis:
        st.session_state["_minute_basis"] = next(key for key, label in labels.items() if adj == label)
    if adj == AUCTION_LABEL:
        release = auctions[day]
        provisional = provisional_on_day(settings, day, release)
        st.write(f"当日名单 {release['expected']:,} 只 · 有竞价成交且价格通过 {release['traded']:,} 只 · "
                 f"已核准零成交 {release['no_trade']:,} 只 · 智能选股待核 {provisional:,} 只 · "
                 f"缺值或其他待核 {release['flagged']-provisional:,} 只")
        code = _minute_symbol(day, "auction")
        auction_table(settings, release, code)
        return
    if adj == DERIVED_LABEL:
        show_derived_prices(reader, derived[0], selected)
        return
    table = {"普通": "plain", "后复权": "post"}[adj]
    manifest = reader.json(selected["ref"])
    if manifest["version"] != selected["version"] or manifest["trade_date"] != day:
        raise ValueError("minute_index_version_mismatch")
    stats = manifest["statistics"][table]
    st.markdown(
        f"**{adj}价格通过 {stats['securities']:,} / {stats['expected']:,} 只**　"
        f"可查 {stats['rows']:,} 根分钟线"
    )
    st.write(
        "　".join(
            f"{REASONS.get(k, k)} {n:,} 只"
            for k, n in sorted(stats["coverage"].items())
            if k != "accepted"
        )
    )
    audits = timeout_groups(settings, reader, selected, table)
    for audit in audits:
        st.caption(f"超时请求复查（当时结果） · {audit['requests']} 次请求涉及 {audit['stocks']:,} 只股票，"
                   f"{audit['accepted']:,} 只价格通过，{len(audit['suspended'])} 只停牌，"
                   f"{len(audit['reviews'])} 只另存单股复查。")
    recheck_pointer = settings.reports / KIND / "rechecks" / day / "current.json"
    if recheck_pointer.is_file():
        try:
            recheck = reader.json(json.loads(recheck_pointer.read_bytes()))
            if (recheck["trade_date"], recheck["adjustment"], recheck["partition"]) == (day, table, selected["ref"]):
                st.caption(recheck["summary"])
        except (OSError, ValueError, KeyError, TypeError):
            st.caption("当日复查记录暂时无法核对。")
    checked = ifind_checks(settings, reader, selected, manifest) if table == "plain" else {}
    if table == "plain":
        st.caption(
            f"逐日合计核过成交股数 {stats['shares_verified']:,} 只、成交额 {stats['cny_verified']:,} 只。"
        )
    else:
        st.caption("后复权成交量和成交额按供应商原值展示。")
    symbol = _minute_symbol(day, table)
    if symbol:
        if table == "plain" and day in auctions:
            auction_table(settings, auctions[day], symbol)
            st.markdown("**09:31 起的普通分钟线**")
        coverage = read_rows(
            reader, selected["ref"], "coverage", symbol=symbol, adjustment=table, limit=1
        )
        if not coverage:
            st.info("该代码不在所选交易日的冻结名单。")
        else:
            verdict = coverage[0]["status"]
            st.write(f"{symbol} · {REASONS.get(verdict, verdict)}")
            review = next((a["reviews"][symbol] for a in audits if symbol in a["reviews"]), None)
            external = checked.get(symbol)
            if external and external["reasons"]:
                fields = "、".join(IFIND_DIFFERENCES.get(k,k) for k in external["reasons"])
                st.caption(f"iFinD 复核待确认 · 差异涉及{fields}。")
            if external and external.get("dispute_review"):
                show_disputed_minute(reader, external, day, symbol)
            labels = {"bar_time": "分钟", "open": "开", "high": "高", "low": "低", "close": "收",
                      "volume_native": "原始量", "amount_native": "原始额", "num_trades": "笔数"}
            if verdict == "accepted" or review:
                if review and verdict != "accepted":
                    frame = reviewed_rows(settings, reader, day, table, symbol, review)
                    if review["quality_status"] != verdict or len(frame) != review["rows"]:
                        raise ValueError("minute_recheck_coverage_mismatch")
                    st.write(f"{symbol} · 供应商单股复查 · {len(frame)} 根")
                    clock = pd.Timestamp(review["first_trade_time"]).strftime("%H:%M")
                    st.caption(f"最早 {review['opening_zero_trade_bars']} 根分钟线成交量和笔数均为零，"
                               f"显示昨收 {review['previous_close']:.2f} 元。{clock} 首根有成交的分钟线"
                               f"开盘 {review['first_trade_open']:.2f} 元，与日线开盘一致。")
                    labels["has_trades"] = "有成交"
                else:
                    frame = _minute_price_preview(reader, selected, table, symbol)
                    if coverage[0].get("opening_check") == "first_traded_minute":
                        info = coverage[0]
                        clock = pd.Timestamp(info["first_traded_at"]).strftime("%H:%M")
                        st.write(f"{symbol} · iFinD 核对通过 · {len(frame)} 根正式普通分钟线")
                        st.caption(f"开头 {info['leading_empty_minutes']} 分钟零成交。首个有成交分钟为 {clock}，"
                                   f"开盘 {info['ref_open']:.2f} 元，全天 {info['ifind_daily_trades']:,} 笔。"
                                   "表中保留 PandaData 原始分钟价。")
                        frame["has_trades"] = frame["num_trades"] > 0
                        labels["has_trades"] = "有成交"
                    elif coverage[0].get("opening_check") == PREFERRED:
                        st.write(f"{symbol} · 按指定来源收录 · {len(frame)} 根正式普通分钟线")
                        st.caption(f"四价、量额来自 iFinD。逐分钟笔数来自 PandaData，"
                                   f"全天 {int(frame['num_trades'].sum()):,} 笔。"
                                   f"两家成交量有 {int(frame['num_trades_timing_diff'].sum())} 个分钟的归属不同。")
                        labels.update(volume_native="成交股数", amount_native="成交额（元）",
                                      num_trades="成交笔数（PandaData）", num_trades_timing_diff="成交量分时差异")
                with st.container(key="minute_price_bars"):
                    st.dataframe(frame[list(labels)].rename(columns=labels), hide_index=True)
            elif coverage[0].get("m_close") is not None:
                row = coverage[0]
                st.write(f"分钟汇总收盘 {row['m_close']}，日线对照 {row['ref_close']}。")
    else:
        _minute_price_preview(reader, selected, table)
    st.caption("日分区版本 " + selected["version"])
