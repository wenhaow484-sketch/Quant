"""Opt-in real page acceptance for the published minute index, using disposable UI preferences."""

import csv
from decimal import Decimal
from urllib.parse import urlencode
import json
import re
import sys

from playwright.sync_api import expect, sync_playwright

from browser_record_names import main
from browser_research_lab import choose
from quant_core.minute_catalog import DERIVED, bars, derived_partitions, partitions
from quant_core.config import load_settings
from quant_core.minute_job import END, START, job_folder
from quant_core.minute_review import reviewed_rows, timeout_groups
from quant_core.minute_source import KIND
from quant_core.published_experiments import PublicationReader


def check_timeouts(page, origin, settings):
    day, code = "2026-08-11", "002694.SZ"
    reader = PublicationReader(settings)
    selected = partitions(settings, day, day)
    if not selected or not (groups := timeout_groups(settings, reader, selected[0], "plain")):
        return False
    expected = reviewed_rows(settings, reader, day, "plain", code, groups[0]["reviews"][code])
    page.add_init_script("window.showSaveFilePicker = async () => { throw new DOMException('Headless', 'NotSupportedError'); };")
    def open_bars(day, adjustment, code):
        query = dict(page="数据质量", view="minute", minute_day=day, minute_adjustment=adjustment, minute_symbol=code)
        page.goto(origin + "/?" + urlencode(query))
        expect(page.get_by_role("textbox", name="分钟证券代码")).to_have_value(code, timeout=35000)

    open_bars(day, "plain", code)
    expect(page.get_by_text(re.compile("4 次请求涉及 512 只股票，511 只价格通过，0 只停牌，1 只另存单股复查"))).to_be_visible()
    published = code in reader.json(selected[0]["ref"])["inputs"].get("opening_review",{}).get("codes",[])
    if published:
        expect(page.get_by_text(f"{code} · iFinD 核对通过 · 240 根正式普通分钟线", exact=True)).to_be_visible()
        expect(page.get_by_text(re.compile("首个有成交分钟为 09:34，开盘 2.17 元，全天 616 笔"))).to_be_visible()
    else:
        expect(page.get_by_text(f"{code} · 供应商单股复查 · 240 根", exact=True)).to_be_visible()
        expect(page.get_by_text(re.compile("09:34 首根有成交的分钟线开盘 2.17 元"))).to_be_visible()
    grid = page.get_by_test_id("stDataFrame")
    grid.hover()
    with page.expect_download() as download:
        grid.get_by_role("button", name="Download as CSV").click()
    with download.value.path().open(encoding="utf-8-sig", newline="") as content:
        rows = list(csv.DictReader(content))
    assert len(rows) == len(expected) == 240
    for row, saved in zip(rows, expected.itertuples()):
        assert saved.bar_time.strftime("%Y-%m-%d %H:%M:%S") in row["分钟"].replace("T", " ")
        assert (row["有成交"].lower() == "true") == saved.has_trades
        for label, field in zip(("开", "高", "低", "收", "原始量", "原始额", "笔数"),
                                ("open", "high", "low", "close", "volume_native", "amount_native", "num_trades")):
            assert Decimal(row[label]) == Decimal(str(getattr(saved, field)))
    open_bars("2026-07-23", "post", "002036.SZ")
    expect(page.get_by_role("radio", name="后复权", exact=True)).to_be_checked()
    expect(page.get_by_text("002036.SZ · 停牌，返回零成交占位", exact=True)).to_be_visible()
    expect(page.get_by_text(re.compile("1 次请求涉及 16 只股票，14 只价格通过，2 只停牌"))).to_be_visible()
    if published:
        open_bars("2026-11-04", "plain", "688622.SH")
        november, = partitions(settings, "2026-11-04", "2026-11-04")
        mixed = "688622.SH" in reader.json(november["ref"])["inputs"]["opening_review"].get("preferred_codes", [])
        if mixed:
            expect(page.get_by_text("688622.SH · 按指定来源收录 · 240 根正式普通分钟线", exact=True)).to_be_visible()
        else:
            expect(page.get_by_text(re.compile("iFinD 复核待确认 · 差异涉及"))).to_be_visible()
        expect(page.get_by_test_id("stDataFrame")).to_have_count(int(mixed))
    return True


def check_disputes(page, origin, settings):
    reader = PublicationReader(settings)
    pointer = settings.reports / KIND / "opening_review" / "ifind" / "current.json"
    if not pointer.exists():
        return 0
    release = reader.json(json.loads(pointer.read_bytes()))
    if not release.get("dispute_review"):
        return 0
    page.add_init_script("window.showSaveFilePicker = async () => { throw new DOMException('Headless', 'NotSupportedError'); };")
    cases = reader.json(release["dispute_review"])["cases"]
    for case in cases:
        code, day = case["stock_code"], case["day"]
        page.goto(origin + "/?" + urlencode(dict(page="数据质量", view="minute", minute_day=day,
                                                 minute_adjustment="plain", minute_symbol=code)))
        first = case["first_price"]
        expect(page.get_by_text(f"至少一方有成交时，首次分钟价差在 {first['time']}。", exact=True)).to_be_visible(timeout=35000)
        table = page.get_by_test_id("stTable")
        for name, values in [(f"PandaData 分钟 {first['time']}", first["panda"]), (f"iFinD 分钟 {first['time']}", first["ifind"]),
                             ("PandaData 普通日线", case["panda_daily"]), ("iFinD 普通日线", case["ifind_daily"])]:
            row = table.get_by_role("row").filter(has=page.get_by_text(name, exact=True))
            expect(row).to_have_count(1)
            assert row.locator("td").all_text_contents() == [f"{v:.2f}" for v in values]
        snapshot_price = case["decision"] == "accepted_open_snapshot"
        mixed = release.get("preferred_quotes") and code in release["added"].get(day, [])
        expect(page.get_by_test_id("stDataFrame")).to_have_count(int(bool(snapshot_price or mixed)))
        if snapshot_price:
            expect(page.get_by_text(f"{code} · iFinD 核对通过 · 240 根正式普通分钟线",exact=True)).to_be_visible()
        if mixed:
            expect(page.get_by_text(f"{code} · 按指定来源收录 · 240 根正式普通分钟线",exact=True)).to_be_visible()
            grid = page.get_by_test_id("stDataFrame")
            grid.hover()
            with page.expect_download() as formal_download:
                grid.get_by_role("button", name="Download as CSV").click()
            with formal_download.value.path().open(encoding="utf-8-sig", newline="") as f:
                official = list(csv.DictReader(f))
            assert len(official) == len(case["bars"]) == 240
            for h, b in zip(official, case["bars"]):
                assert b["time"] in h["分钟"]
                assert [float(h[p]) for p in "开高低收"] == b["ifind"]
                assert float(h["成交股数"]) == b["ifind_volume"] and float(h["成交额（元）"]) == b["ifind_amount"]
                assert int(h["成交笔数（PandaData）"]) == b["panda_trades"]
                assert (h["成交量分时差异"].lower() == "true") == (b["panda_volume"] != b["ifind_volume"])
        with page.expect_download() as download:
            page.get_by_text("下载两家 240 分钟对照",exact=True).click()
        with download.value.path().open(encoding="utf-8-sig",newline="") as f:
            rows=list(csv.DictReader(f))
        assert len(rows)==len(case["bars"])==240
        for saved, shown in zip(case["bars"],rows):
            assert shown["分钟"] == saved["time"]
            for provider, label in (("panda","PandaData"), ("ifind","iFinD")):
                assert [float(shown[label+x]) for x in "开高低收"] == saved[provider]
                assert float(shown[label+"成交股数"]) == saved[provider+"_volume"]
                assert float(shown[label+"成交额"]) == saved[provider+"_amount"]
    return len(cases)


def check_sample(page, origin, settings):
    reader=PublicationReader(settings)
    pointer=settings.reports/KIND/"ifind_random_sample"/"v1"/"current.json"
    sample=reader.json(json.loads(pointer.read_bytes()))
    page.goto(origin + "/?" + urlencode(dict(page="数据质量", view="minute")))
    page.get_by_text("跨来源抽样与历次采集记录", exact=True).click(timeout=35000)
    toggle=page.get_by_text("PandaData 与 iFinD 的抽样差异",exact=True)
    expect(toggle).to_be_visible(timeout=35000)
    toggle.click()
    target=page.get_by_role("row").filter(has=page.get_by_text("有成交时的四价或分钟股数有差异",exact=True))
    group=sample["summary"]["random"]
    expect(target).to_contain_text(f"{group['metrics']['price_or_volume']['days']}/{group['comparable']}")
    with page.expect_download() as saved:
        page.get_by_text("下载抽样逐股结果",exact=True).click()
    with saved.value.path().open(encoding="utf-8-sig",newline="") as file:
        rows=list(csv.DictReader(file))
    assert len(rows)==len(sample["rows"])
    for row, data in zip(rows,sample["rows"],strict=True):
        assert (row["样本组"],row["日期"],row["证券代码"])==(data["group"],data["day"],data["stock_code"])
        if data.get("valid"):
            assert float(row["四价或股数差异分钟"])==data["price_or_volume"]
    return len(rows)


def check_derived(page, origin, settings):
    day, code = "2026-09-01", "000006.SZ"
    if not derived_partitions(settings, day, day):
        current = partitions(settings, day, day)
        if not current:
            return
        # 2026-09-01 acquired native post-adjusted bars after the derived release.
        # Its old bookmark must not silently switch to another price basis.
        stats = current[0]["statistics"]["post"]
        page.goto(origin + "/?" + urlencode(dict(page="数据质量", view="minute", minute_day=day,
                                                 minute_adjustment=DERIVED, minute_symbol=code)))
        expect(page.get_by_text(f"{day} 当前未提供「推算后复权」。请选择上方可用口径。")).to_be_visible(timeout=35000)
        page.get_by_role("radiogroup", name="分钟价格口径").get_by_text("后复权", exact=True).click()
        expect(page.get_by_text(f"后复权价格通过 {stats['securities']:,} / {stats['expected']:,} 只",
                                exact=True)).to_be_visible(timeout=35000)
        expect(page.get_by_role("textbox", name="分钟证券代码")).to_have_value(code)
        expect(page.get_by_text(f"{code} · 价格通过", exact=True)).to_be_visible()
        expect(page.get_by_text(f"{code} · 已显示 240 / 240 根分钟线", exact=True)).to_be_visible()
        print("Native post", day, stats["securities"], stats["rows"], flush=True)
        return
    expected = bars(settings, day, day, DERIVED, symbol=code, limit=240)
    assert len(expected) == 240
    # Exercise Streamlit's ordinary browser download when Chrome has no interactive file picker.
    page.add_init_script("window.showSaveFilePicker = async () => { throw new DOMException('Headless', 'NotSupportedError'); };")
    page.goto(origin + "/?" + urlencode(dict(page="数据质量", view="minute", minute_day=day,
                                             minute_adjustment=DERIVED)))
    expect(page.get_by_role("radio", name="推算后复权", exact=True)).to_be_checked(timeout=35000)
    search = page.get_by_role("textbox", name="分钟证券代码")
    search.fill(code)
    search.press("Enter")
    expect(page.get_by_text(f"{code} · 推算后复权 · 240 根", exact=True)).to_be_visible()
    grid = page.get_by_test_id("stDataFrame")
    for show_bounds in (False, True):
        if show_bounds:
            page.get_by_text("显示每个价格的上下界", exact=True).click()
            expect(page.get_by_role("checkbox", name="显示每个价格的上下界")).to_be_checked()
        for _ in range(3):
            grid.hover()
            with page.expect_download() as download:
                grid.get_by_role("button", name="Download as CSV").click()
            with download.value.path().open(encoding="utf-8-sig", newline="") as content:
                rows = list(csv.DictReader(content))
            if rows and ("开下界" in rows[0]) == show_bounds:
                break
        assert len(rows) == len(expected) and ("收上界" in rows[0]) == show_bounds
        for screen, stored in zip(rows, expected):
            for field, label in zip(("open", "high", "low", "close"), "开高低收"):
                assert Decimal(screen[label]) == stored[field]
                assert screen[label + "标记"] == ("可唯一确定" if stored[field + "_is_unique"] else "估算")
                if show_bounds:
                    assert Decimal(screen[label + "下界"]) == stored[field + "_lower"]
                    assert Decimal(screen[label + "上界"]) == stored[field + "_upper"]
    search.fill("002274.SZ")
    search.press("Enter")
    expect(page.get_by_text(re.compile("该证券当日没有推算价格。普通线覆盖记录为“停牌"))).to_be_visible()
    radio = page.get_by_role("radiogroup", name="分钟价格口径")
    radio.get_by_text("后复权", exact=True).click()
    expect(page.get_by_text("后复权价格通过 0 / 5,213 只", exact=True)).to_be_visible()
    radio.get_by_text("普通", exact=True).click()
    expect(page.get_by_text("普通价格通过 5,206 / 5,213 只", exact=True)).to_be_visible()
    choose(page, "分钟交易日", "2026-09-02")
    expect(radio.get_by_role("radio", name="推算后复权", exact=True)).to_have_count(0)


def check(origin, store):
    entries = partitions(store.settings, START, END)
    if not entries:
        raise ValueError("分钟页面验收需要已登记日分区")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 1360, "height": 850})
        page.goto(origin + "/?" + urlencode({"page": "数据质量", "view": "minute"}))
        expect(page.get_by_role("button", name="← 返回研究数据总览")).to_be_visible(timeout=35000)
        expect(page.get_by_role("heading", name="沪深 A 股 1 分钟行情")).to_be_visible()
        choose(page, "质量视图", "最新收盘数据")
        expect(page.get_by_role("heading", name="日线", exact=True)).to_be_visible()
        page.goto(origin + "/?" + urlencode({"page": "数据质量"}))
        choose(page, "质量视图", "分钟行情")
        expect(page.get_by_role("heading", name="沪深 A 股 1 分钟行情")).to_be_visible(timeout=35000)
        page.get_by_text("跨来源抽样与历次采集记录", exact=True).click(timeout=35000)
        folder = job_folder(store.settings, START, END, 512)
        if (folder / "plan.json").is_file():
            expect(page.get_by_text(re.compile(r"已登记 [\d,]+ / 3,375 个交易日"))).to_be_visible()
        if (folder / "run.json").is_file() and json.loads((folder / "run.json").read_bytes()).get(
            "phase"
        ) == "waiting_quota":
            expect(page.get_by_text(re.compile("正在等待.*额度，预计北京时间"))).to_be_visible()
        if (store.settings.state / "api_control.duckdb").is_file():
            for module in ("分钟", "日线"):
                expect(page.get_by_text(re.compile("今日" + module + "模块"))).to_be_visible()
        page.get_by_text("跨来源抽样与历次采集记录", exact=True).click()
        for i, adj in ((0, "普通"), (min(1, len(entries) - 1), "后复权")):
            if adj == "后复权":
                page.set_viewport_size({"width": 390, "height": 844})
            item = entries[i]
            choose(page, "分钟交易日", item["day"])
            basis = page.locator(".st-key-minute_quality_adjustment_" + item["day"])
            expect(basis).to_be_visible(timeout=35000)
            basis.get_by_text(adj, exact=True).click()
            stats = item["statistics"]["plain" if adj == "普通" else "post"]
            label = f"{adj}价格通过 {stats['securities']:,} / {stats['expected']:,} 只"
            expect(page.get_by_text(label, exact=True)).to_be_visible()
            search = page.get_by_role("textbox", name="分钟证券代码")
            search.fill("000001.SZ")
            search.press("Enter")
            expect(page.get_by_text("000001.SZ · 价格通过", exact=True)).to_be_visible()
            table = page.locator(".st-key-minute_price_bars").get_by_test_id("stDataFrame")
            expect(table).to_have_count(1, timeout=15000)
            expect(table).to_be_visible(timeout=15000)
        choose(page, "分钟交易日", entries[0]["day"])
        selected = page.locator(".st-key-minute_quality_adjustment_" + entries[0]["day"])
        expect(selected.get_by_role("radio", name="后复权", exact=True)).to_be_checked(timeout=35000)
        expect(search).to_have_value("000001.SZ")
        search.fill("000000.SZ")
        search.press("Enter")
        expect(page.get_by_text("该代码不在所选交易日的冻结名单。", exact=True)).to_be_visible()
        page.set_viewport_size({"width": 1360, "height": 850})
        check_derived(page, origin, store.settings)
        print("Timeouts checked", check_timeouts(page, origin, store.settings), flush=True)
        print("Dispute cases", check_disputes(page, origin, store.settings), flush=True)
        if (store.settings.reports / KIND / "ifind_random_sample/v1/current.json").is_file():
            print("Vendor samples", check_sample(page, origin, store.settings), flush=True)
        browser.close()
    print("Verified minute quality day selection, both adjustments, security bars and missing membership.")


if __name__ == "__main__":
    if sys.argv[1:] in (["--live-disputes"],["--live-sample"]):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width":1360,"height":850})
            probe = check_sample if sys.argv[1]=="--live-sample" else check_disputes
            print("Verified live records", probe(page, "http://127.0.0.1:8501", load_settings()))
            browser.close()
    else:
        main(check)
