"""Opt-in read-only verification of the local workbench's opening-auction and minute views."""

from pathlib import Path
import csv
import sys
from urllib.parse import urlencode

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quant_core.config import load_settings
from quant_core.minute_catalog import partitions, read_rows
from quant_core.opening_auction import catalog, read_auction, releases
from quant_core.published_experiments import PublicationReader


def main(base="http://127.0.0.1:8501/"):
    settings = load_settings()
    auction_days = releases(settings)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000}, locale="zh-CN")
        page.set_default_timeout(35000)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.add_init_script("window.showSaveFilePicker = async () => { throw new DOMException('Headless','NotSupportedError'); };")

        def visit(day, code, adjustment):
            query = dict(page="数据质量", view="minute", minute_day=day, minute_symbol=code,
                         minute_adjustment=adjustment)
            page.goto(base + "?" + urlencode(query))
            saved, = read_auction(settings, auction_days[day]["ref"], code)
            row = page.get_by_role("row").filter(has=page.get_by_text(code, exact=True))
            expect(row).to_contain_text("09:30", timeout=20000)
            expect(row).to_contain_text(f"{saved['auction_volume_shares']:,}")
            expect(row).to_contain_text(f"{saved['auction_amount_cny']:,.2f}")
            expect(row).to_contain_text(f"{saved['auction_price']:.2f}")
            expect(row).to_contain_text("iFinD")

        visit("2021-11-29", "000001.SZ", "auction")
        symbol = page.get_by_role("textbox", name="竞价证券代码")
        symbol.fill("nonexistent")
        symbol.press("Enter")
        expect(page.get_by_text("当天的竞价名单中没有这个代码。")).to_be_visible()
        with catalog(settings) as db:
            fields = {r[0] for r in db.execute("describe opening_auction_daily").fetchall()}
            derived = (db.execute("""select trade_date::varchar,stock_code from opening_auction_daily
                    where amount_basis='shares_times_unadjusted_open' order by 1 desc,2 limit 1""").fetchone()
                       if "amount_basis" in fields else None)
        if derived:
            visit(*derived, "auction")
            expect(page.get_by_role("row").filter(has=page.get_by_text(derived[1], exact=True))).to_contain_text("按开盘价计算")
        visit("2026-05-14", "300873.SZ", "plain")
        grid = page.get_by_test_id("stDataFrame")
        expect(grid).to_be_visible()
        grid.hover()
        with page.expect_download() as download:
            grid.get_by_role("button", name="Download as CSV").click()
        with download.value.path().open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        day, = partitions(settings, "2026-05-14", "2026-05-14")
        bars = read_rows(PublicationReader(settings), day["ref"], "plain", symbol="300873.SZ", limit=240)
        assert len(rows) == len(bars) == 240 and "09:31:00" in rows[0]["分钟"]
        assert float(rows[0]["原始量"]) == bars[0]["volume_native"]
        assert float(rows[0]["原始额"]) == bars[0]["amount_native"]
        page.get_by_role("radiogroup").get_by_text("开盘集合竞价", exact=True).click()
        expect(page.get_by_role("textbox", name="竞价证券代码")).to_be_visible()
        expect(grid).to_have_count(0)
        page.wait_for_function("new URLSearchParams(location.search).get('minute_adjustment')==='auction'")
        page.reload()
        expect(page.get_by_role("textbox", name="竞价证券代码")).to_have_value("300873.SZ", timeout=20000)
        expect(page.get_by_role("row").filter(has=page.get_by_text("300873.SZ", exact=True))).to_contain_text("09:30")
        query = dict(page="数据质量", view="minute", minute_day="2026-05-14",
                     minute_symbol="300873.SZ", minute_adjustment="post_derived")
        page.goto(base + "?" + urlencode(query))
        expect(page.get_by_text("2026-05-14 当前未提供「推算后复权」。请选择上方可用口径。")).to_be_visible()
        expect(page.get_by_role("textbox", name="竞价证券代码")).to_have_count(0)
        page.get_by_role("radiogroup").get_by_text("开盘集合竞价", exact=True).click()
        expect(page.get_by_role("textbox", name="竞价证券代码")).to_have_value("300873.SZ")
        page.wait_for_function("new URLSearchParams(location.search).get('minute_adjustment')==='auction'")
        assert not errors, errors
        browser.close()
    print("PASS opening auction, stock lookup, ordinary 240-bar download, adjustment switch")


if __name__ == "__main__":
    main()
