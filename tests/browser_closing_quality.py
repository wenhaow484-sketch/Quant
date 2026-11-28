"""Opt-in Chrome check of the published daily data, with a disposable copy of UI preferences."""

from urllib.parse import urlencode

from playwright.sync_api import expect, sync_playwright

from browser_record_names import main
from browser_research_lab import choose
from quant_core.closing_update import latest, load_day
from quant_core.stock_names import names_for_display
from ui.closing_quality import FIELDS


def check(origin, store, *, direct=False, screenshot_dir=None):
    release = latest(store.settings)
    if not release or not release["dates"]:
        raise ValueError("逐日收盘浏览器验收需要已发布的数据")
    dates = sorted(release["dates"])
    notes = names_for_display(store.settings)
    url = origin + "/?" + urlencode({"page": "数据质量", **({"view": "closing"} if direct else {})})
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        for width, day in [(1440, dates[-1]), (390, dates[0])]:
            page = browser.new_page(viewport={"width": width, "height": 920}, has_touch=width < 600)
            page.goto(url)
            if direct:
                expect(page.get_by_role("radio", name="最新收盘数据", exact=True)).to_be_checked(timeout=35000)
            else:
                choose(page, "质量视图", "最新收盘数据")
            expect(page.get_by_text(f"数据截至 {dates[-1]}", exact=False)).to_be_visible(timeout=35000)
            page.get_by_text("逐日覆盖与发布口径", exact=True).click()
            expect(page.get_by_role("cell", name=day, exact=True)).to_be_visible()
            page.get_by_text("逐日覆盖与发布口径", exact=True).click()
            choose(page, "收盘交易日", day)
            expect(page.get_by_role("heading", name=f"{day} · 字段覆盖", exact=True)).to_be_visible()
            frame = load_day(store.settings, day, release=release)
            for label, key in (("有供应商日市值", "market_cap_cny"), ("可计算 EP", "ep"), ("可计算 BP", "bp")):
                pair = page.locator(".study-facts > div").filter(has=page.get_by_text(label, exact=True))
                expect(pair.locator("dd")).to_have_text(f"{frame[key].notna().sum():,} / {len(frame):,}")
            field = next((k for k in FIELDS if frame[k].isna().any()), "close")
            missing = frame[field].isna()
            choose(page, "查看字段", FIELDS[field])
            expect(page.get_by_text(f"缺失 {int(missing.sum()):,} / {len(frame):,} 只",
                                    exact=False)).to_be_visible()
            if missing.any():
                stock = frame.loc[missing, "stock_code"].iloc[-1]
            else:
                page.get_by_role("radiogroup", name="证券范围").get_by_text("全部证券", exact=True).click()
                stock = frame.stock_code.iloc[-1]
            search = page.get_by_role("textbox", name="查找证券代码")
            search.fill(stock)
            search.press("Enter")
            cell = page.get_by_role("cell").filter(has=page.get_by_text(stock,exact=True))
            expect(cell).to_contain_text('（'+(notes.get(stock) or '简称待核')+'）')
            expect(page.get_by_text("当前匹配 1 只", exact=False)).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            detail = page.locator(".report-table-wrap").filter(has=cell)
            assert detail.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
            if screenshot_dir is not None:
                screenshot_dir.mkdir(parents=True, exist_ok=True)
                page.locator('[data-testid="stMain"]').evaluate("main => main.scrollTo(0, 0)")
                page.screenshot(path=screenshot_dir / f"closing-quality-{width}.png", full_page=True)
                cell.scroll_into_view_if_needed()
                page.screenshot(path=screenshot_dir / f"closing-quality-{width}-security.png")
            print(f"Chrome {width}px: {day}, {field}, {stock}, {int(missing.sum())}/{len(frame)} missing")
            page.close()
        browser.close()


if __name__ == "__main__":
    main(check)
