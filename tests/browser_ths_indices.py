"""Read-only browser smoke test against the local published index screen."""
import argparse
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import expect, sync_playwright


def check_overview(page):
    panel = page.locator(".st-key-cov_ths_indices")
    index_section = panel.get_by_role("heading", name="同花顺板块与指数", level=2, exact=True)
    finance_section = page.get_by_role("heading", name="财务与估值", level=2, exact=True)
    ranking_button = panel.locator(".st-key-ths_indices_open").get_by_role("button", name="查看指数榜单")
    for item in (index_section, ranking_button, finance_section):
        expect(item).to_be_visible(timeout=90000)
    expect(page.get_by_text("其他数据资产与目录库巡检", exact=True)).to_have_count(0)
    expect(panel.get_by_role("heading", name="财务与估值", exact=True)).to_have_count(0)
    assert parse_qs(urlsplit(page.url).query).get("view") == ["overview"]
    # Both sections must be at the same level. Place the action with its own
    # title, above finance, even when the two datasets have no records.
    assert index_section.evaluate(
        """(title, [button, finance]) => {
            const follows = (first, second) =>
                Boolean(first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING);
            return follows(title, button) && follows(button, finance)
                && Math.max(title.getBoundingClientRect().bottom, button.getBoundingClientRect().bottom)
                    <= finance.getBoundingClientRect().top;
        }""",
        [ranking_button.element_handle(), finance_section.element_handle()],
    ), "同花顺指数栏目及其榜单入口应位于财务与估值上方"
    return ranking_button


def run(port):
    origin = f"http://127.0.0.1:{port}/"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 960})
        page.goto(origin + "?" + urlencode({"page": "数据与运维", "view": "overview"}))
        check_overview(page).click()
        metric = page.get_by_test_id("stMetric").filter(has_text="目录内指数").get_by_test_id("stMetricValue")
        expect(metric).to_be_visible(timeout=60000)
        assert parse_qs(urlsplit(page.url).query).get("view") == ["ths-indices"]
        initial = int(metric.inner_text().replace(",", ""))
        expect(page.get_by_text("当日有涨幅", exact=True)).to_be_visible()
        page.get_by_text("概念指数", exact=True).click()
        expect(metric).not_to_have_text(str(initial), timeout=60000)
        concepts = int(metric.inner_text().replace(",", ""))
        assert 0 < concepts < initial
        page.get_by_text("板块成分", exact=True).click()
        page.get_by_text("大盘风向（样本）", exact=True).click()
        expect(metric).to_have_text("2", timeout=60000)
        page.get_by_text("同花顺指数", exact=True).click()
        expect(metric).to_have_text(str(initial), timeout=60000)
        page.get_by_text("优先核对的 16 个指数 · 覆盖进度", exact=True).click()
        expect(page.get_by_text("备用接口已实测", exact=False)).to_be_visible(timeout=60000)
        page.get_by_text("历史日行情 · 已归档与缺口", exact=True).click()
        expect(page.get_by_text("个指数日", exact=False).first).to_be_visible(timeout=60000)
        page.get_by_text("查看同期成分与家数覆盖", exact=True).click()
        expect(page.get_by_text("官方涨跌家数 · 已核", exact=False)).to_be_visible(timeout=60000)
        page.get_by_role("button", name="← 返回研究数据总览").click()
        check_overview(page)
        assert not page.locator('[data-testid="stException"]').count()
        browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8501)
    run(parser.parse_args().port)
