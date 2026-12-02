"""Render all eight case decisions and sources after reading back their formal catalog status."""

import argparse
import json
from urllib.parse import urlencode

from disputed_minutes import PARENT_REF
from quant_core.config import load_settings
from quant_core.minute_catalog import connect
from quant_core.minute_source import KIND
from quant_core.published_experiments import PublicationReader


STATUS = {
    "accepted_open_snapshot": "已收录，开盘分钟四价有快照佐证",
    "withheld_snapshot_timing": "暂缓，争议成交在整分钟前已出现在 iFinD 快照",
    "withheld_timing_unresolved": "暂缓，缺少能确定分钟归属的秒级记录",
}


def prices(values):
    return " / ".join(f"{v:.2f}" for v in values)


def decision_text(case, mixed):
    if mixed:
        return ("按指定来源收录，分钟归属有快照佐证" if case["decision"] == "withheld_snapshot_timing"
                else "按指定来源收录，分钟归属保留两家原件")
    return STATUS[case["decision"]]


def detail_lines(case, mixed=False):
    day, code = case["day"], case["stock_code"]
    link = "http://127.0.0.1:8501/?" + urlencode(
        dict(page="数据质量", view="minute", minute_day=day, minute_adjustment="plain", minute_symbol=code)
    )
    first = case["first_price"]
    nd = lambda x: x or "全天一致"
    lines = [
        f"## {day} · {code}",
        "",
        f"{decision_text(case, mixed)}。[在工作台查看该证券日]({link})",
        "",
        f"首个开头空分钟显示价差异在 {case['first_display_difference']}。至少一方有成交时，首次四价差异在 {first['time']}。"
        f"逐分钟成交股数首差为 {nd(case['first_quantity_difference'])}，逐分钟成交额原值首差为 {nd(case['first_raw_amount_difference'])}（包括分与整数元的精度差）。",
        "",
        "| 价格来源 | 开 | 高 | 低 | 收 |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for label, ohlc in [
        (f"PandaData 分钟 {first['time']}", first["panda"]),
        (f"iFinD 分钟 {first['time']}", first["ifind"]),
        ("PandaData 普通日线", case["panda_daily"]),
        ("iFinD 普通日线", case["ifind_daily"]),
        ("PandaData 有成交分钟合成日线", case["panda_aggregate"]),
        ("iFinD 有成交分钟合成日线", case["ifind_aggregate"]),
    ]:
        lines.append("| " + label + " | " + " | ".join(f"{p:.2f}" for p in ohlc) + " |")
    if case["opening_snapshot"]:
        s = case["opening_snapshot"]
        lines += [
            "",
            f"首个成交分钟结束前，{s['time'][11:]} 快照的日开、截至当时的最高、最低及最新价为 {prices(s['ohlc'])}。"
            f"截至该时点累计 {s['volume']:,} 股、{s['amount']:,.2f} 元，与该分钟成交量额一致。",
        ]
    amt = case["full_day_snapshot_amount"]
    if amt:
        lines += [
            "",
            f"收盘时 PandaData 分钟合计、两家日线和 iFinD 快照均为 {amt['day_snapshot_cny']:,.2f} 元，"
            f"iFinD 自身分钟额相加为 {case['ifind_minutes_amount']:,.2f} 元。240 个时点逐一核对累计成交股数均一致，"
            f"累计金额每点最多差 {amt['max_gap_cents']} 分。恰在半元上的点中有 {amt['ties_below']} 个向下、"
            f"{amt['ties_above']} 个向上。正式表保留原始整数元。",
        ]
    if case["boundaries"]:
        lines += [
            "",
            "| 分钟终点 | PandaData 当日累计股数 | iFinD 当日累计股数 | 整分钟前的快照时间、累计股数及最新价 |",
            "| --- | ---: | ---: | --- |",
        ]
        for b in case["boundaries"]:
            s = b["snapshot"]
            evidence = (
                f"{s['time'][11:]}，{s['volume']:,} 股，{s['ohlc'][3]:.2f} 元"
                if s
                else "超出账号三个月快照范围"
            )
            lines.append(
                f"| {b['time']} | {b['panda_cumulative']:,} | {b['ifind_cumulative']:,} | {evidence} |"
            )
    lines += [
        "",
        "| 有成交价或成交量分歧的分钟 | PandaData 开 / 高 / 低 / 收 | iFinD 开 / 高 / 低 / 收 | 股数（PandaData / iFinD） | 金额元（PandaData / iFinD） | PandaData 笔数 |",
        "| --- | --- | --- | ---: | ---: | ---: |",
    ]
    for row in case["bars"]:
        if row["panda_volume"] == row["ifind_volume"] and (row["both_empty"] or not row["differing_prices"]):
            continue
        lines.append(
            f"| {row['time']} | {prices(row['panda'])} | {prices(row['ifind'])} | "
            f"{row['panda_volume']:,} / {row['ifind_volume']:,} | "
            f"{row['panda_amount']:,.2f} / {row['ifind_amount']:,.2f} | {row['panda_trades']:,} |"
        )
    return lines


def render(settings, write):
    reader = PublicationReader(settings)
    root = settings.reports / KIND / "opening_review" / "ifind"
    ref = json.loads((root / "current.json").read_bytes())
    release = reader.json(ref)
    preceding = reader.json(release["previous"]) if release.get("preferred_quotes") else release
    if preceding.get("previous") != PARENT_REF or preceding["dispute_review"] != release["dispute_review"]:
        raise ValueError("dispute_release_not_active")
    data = reader.json(release["dispute_review"])
    counts = release["statistics"]
    lines = [
        "# 8 个股票交易日的分钟差异复核",
        "",
        f"复核 8 个证券日。原名单的 133 项中，正式表现收录 {counts['passed']} 项，{counts['held']} 项留待核对。"
        "下表价格均为不复权，按开、高、低、收排序，单位为元。分钟列给出至少一方有成交时的第一处价差。",
        "",
        "| 日期 | 股票 | 分钟 | PandaData 分钟四价 | iFinD 分钟四价 | 两家日线四价 | 结果 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    verified = 0
    preferred = {(d, code) for d, codes in release.get("added", {}).items() for code in codes
                 if release.get("preferred_quotes")}
    with connect(settings, read_only=True) as db:
        for c in data["cases"]:
            op = c["first_price"]
            mixed = (c["day"], c["stock_code"]) in preferred
            accepted = c["decision"] == "accepted_open_snapshot" or mixed
            n = 240 if accepted else 0
            where = " where trade_date=? and stock_code=?"
            keys = [c["day"], c["stock_code"]]
            coverage = db.execute(
                "select status from minute_coverage" + where + " and adjustment='plain'", keys
            ).fetchall()
            rows = db.execute(
                "select strftime(bar_time,'%H:%M'),open,high,low,close,volume_native,amount_native,num_trades "
                + "from minute_plain"
                + where
                + " order by bar_time",
                keys,
            ).fetchall()
            provider = "ifind" if mixed else "panda"
            expected = [
                (r["time"], *r[provider], r[provider + "_volume"], r[provider + "_amount"], r["panda_trades"])
                for r in c["bars"]
            ]
            if (
                coverage != [("accepted" if accepted else "daily_price_difference",)]
                or len(rows) != n
                or (accepted and rows != expected)
            ):
                raise ValueError("formal_prices_or_coverage_differ:" + str(keys))
            verified += len(rows)
            lines.append(
                f"| {c['day']} | {c['stock_code']} | {op['time']} | {prices(op['panda'])} | {prices(op['ifind'])} | "
                f"{prices(c['panda_daily'])} | {decision_text(c, mixed)} |"
            )
    lines += [
        "",
        (f"八项共 {verified} 根从正式表逐行读回。其中六项按指定来源使用 iFinD 价量额和 PandaData 原始分钟笔数。"
         if preferred else f"本次新增的 {verified} 根从正式表逐行读回。前几个无成交分钟可能显示不同价格，这些原值和成交标记均保留。"
         "在六个未收录的案例中，分钟累计股数在争议边界有差异，到下一分钟重新一致。当日四价不能确定边界内成交的精确时点。"),
        "",
        "iFinD 日内快照记录采样时刻的行情和当日累计数。在开盘首个成交分钟，用开盘以来的最高、最低及最新价核对该分钟四价。盘中使用快照时间及累计量额核对成交的分钟归属。"
        "[iFinD 官方接口说明](https://ftwc.51ifind.com/gwstatic/static/ds_web/quantapi-web/help-center/manual.html)",
        "",
    ]
    for c in data["cases"]:
        lines += detail_lines(c, (c["day"], c["stock_code"]) in preferred) + [""]
    doc = root / "readback" / ref["sha256"] / "8个股票交易日逐项对照.md"
    if write:
        doc.parent.mkdir(parents=True, exist_ok=True)
        body = "\n".join(lines)
        if doc.exists():
            if doc.read_text(encoding="utf-8") != body:
                raise ValueError("dispute_report_already_exists_with_different_content")
        else:
            with doc.open("x", encoding="utf-8", newline="\n") as out:
                out.write(body)
    return doc, verified


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--write", action="store_true")
    print(render(load_settings(), p.parse_args().write))
