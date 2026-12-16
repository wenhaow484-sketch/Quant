"""用本地已发布的已知沪深样本检查真实工作台。"""

import csv
import re
from urllib.parse import urlencode

from playwright.sync_api import expect, sync_playwright


def main(base="http://127.0.0.1:8501/"):
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 1450, "height": 1000}, locale="zh-CN")
        page.set_default_timeout(35000)
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.add_init_script(
            "window.showSaveFilePicker=async()=>{throw new DOMException('Headless','NotSupportedError')}"
        )
        url = base + "?" + urlencode(
            dict(page="数据质量", view="lhb", lhb_day="2025-01-02", lhb_symbol="001314.SZ")
        )
        page.goto(url)
        expect(page.get_by_role("heading", name="沪深 A 股龙虎榜")).to_be_visible(timeout=45000)
        expect(page.get_by_role("textbox", name="龙虎榜股票代码")).to_have_value("001314.SZ")

        def csv_rows(grid):
            grid.scroll_into_view_if_needed()
            grid.hover()
            download_button = grid.get_by_role("button", name="Download as CSV")
            download_button.focus()
            with page.expect_download() as download:
                download_button.press("Enter")
            with download.value.path().open(encoding="utf-8-sig", newline="") as data:
                return list(csv.DictReader(data))

        seats = page.get_by_test_id("stExpander").filter(
            has=page.locator("summary").filter(has_text="席位明细")
        )
        grid = seats.get_by_test_id("stDataFrame")
        events = csv_rows(page.get_by_test_id("stDataFrame").first)
        assert {r["榜单类型"] for r in events} == {"G0007", "T0020"} and len(events) == 2
        assert len(csv_rows(grid)) == 20
        seats.get_by_role("combobox").click()
        page.get_by_role("option", name=re.compile("T0020")).click()
        expect(seats.get_by_role("combobox")).to_have_value(re.compile("T0020"))
        expect(grid.locator('[data-testid="glide-cell-2-0"]')).to_have_text("T0020")
        filtered = csv_rows(grid)
        assert len(filtered) == 10 and {r["榜单类型"] for r in filtered} == {"T0020"}
        assert {int(r["排名"]) for r in filtered if r["营业部"] == "机构专用" and r["方向"] == "卖榜"} == {
            1,
            4,
        }
        page.get_by_text("覆盖与待查日期", exact=True).click()
        expect(page.get_by_text(re.compile("初始区间 1,674 个交易日"))).to_be_visible()
        page.get_by_text("按股票", exact=True).click()
        expect(page.get_by_text("龙虎榜交易日", exact=True)).to_have_count(0)
        code = page.get_by_role("textbox", name="龙虎榜股票代码")
        code.fill("invalid")
        code.press("Enter")
        expect(page.get_by_text("请输入六位股票代码，也可加 .SH 或 .SZ。")).to_be_visible()
        code.fill("001314")
        code.press("Enter")
        expect(page.get_by_text("上榜事件", exact=True)).to_be_visible(timeout=20000)
        page.wait_for_function("new URLSearchParams(location.search).get('lhb_symbol')==='001314'")
        page.reload()
        expect(page.get_by_role("textbox", name="龙虎榜股票代码")).to_have_value("001314", timeout=20000)
        expect(page.get_by_text("上榜事件", exact=True)).to_be_visible(timeout=20000)
        expect(page.get_by_text("龙虎榜交易日", exact=True)).to_have_count(0)
        assert not errors, errors
        browser.close()
        print("龙虎榜真实页面、日期和股票筛选、两种原因、同名席位及导出均通过")


if __name__ == "__main__":
    main()
