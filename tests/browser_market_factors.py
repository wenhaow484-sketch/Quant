"""Opt-in Chrome acceptance of market coverage, monthly drilldown and formula publication."""

import argparse
from time import monotonic
from urllib.parse import urlencode

from playwright.sync_api import expect, sync_playwright

from browser_record_names import main
from browser_research_lab import choose
from quant_core.market_factor_store import current_market
from quant_core.market_formula_store import formula_catalog
from quant_core.market_seam_audit import load_audit
from test_market_factor_view import fixture
from ui.market_factor_sources import release_refs


def check(origin, store, *, synthetic):
    ref, body = current_market(store.settings)
    month = "2019-07" if "2019-07" in body["months"] else min(body["months"])
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 1400, "height": 1040})
        page.set_default_timeout(35000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(origin + "/?" + urlencode({"page": "数据质量"}))
        choose(page, "质量视图", "历史行情因子")
        if current_market(store.settings)[0] != ref:
            choose(page,"行情数据版本","历史版本 · "+ref["sha256"][:12])
        expect(page.get_by_text("行情发布 SHA-256 · " + ref["sha256"], exact=True)).to_be_visible()
        expect(page.locator('button[data-factor="mom_5"][data-month="2012-01"]')).to_have_count(1)
        if synthetic:
            previous, = set(release_refs(store.settings, ref)) - {ref["sha256"]}
            choose(page, "行情数据版本", "历史版本 · " + previous[:12])
            expect(page.get_by_text("行情发布 SHA-256 · "+previous,exact=True)).to_be_visible(timeout=35000)
            historical = page.get_by_role("button",name="5日动量 · 2019-07 Core 已验收，因子待发布",exact=True)
            expect(historical).to_have_attribute("class", "waiting")
            historical.click()
            expect(page.get_by_text("Core 已验收，因子待发布", exact=True)).to_be_visible()
            choose(page, "行情数据版本", "最新已发布 · " + ref["sha256"][:12])
            expect(page.get_by_text("行情发布 SHA-256 · "+previous,exact=True)).to_have_count(0,timeout=35000)
        expect(page.get_by_role("combobox",name="时间轴年份",exact=True)).to_have_count(1,timeout=35000)
        expect(page.get_by_role("combobox",name="时间轴年份",exact=True)).to_have_count(1,timeout=35000)
        choose(page, "时间轴年份", month[:4])
        page.locator(f'button[data-factor="mom_20"][data-month="{month}"]').click()
        expect(page.get_by_role("heading", name="20日动量 · "+month, exact=True)).to_be_visible()
        if (seams := body.get("sources", {}).get("market_seams")) and month=="2019-07":
            from quant_core.published_experiments import PublicationReader
            proof = PublicationReader(store.settings).json(seams)["seams"].get("2019-06:2019-07")
            if proof:
                expect(page.get_by_text("接缝证明 SHA-256 · "+proof["sha256"], exact=True)).to_be_visible()
            audit = load_audit(store.settings,ref,month)
            if audit:
                expect(page.get_by_text("逐键核对 SHA-256 "+audit[0]["sha256"], exact=False)).to_be_visible()
        page.locator(f'button[data-factor="mom_5"][data-month="{month}"]').click()
        expect(page.get_by_role("heading", name="5日动量 · "+month, exact=True)).to_be_visible()
        calendar = body["months"][month]["calendar"]
        detail = f".st-key-market_detail_{ref['sha256']}_mom_5_{month}"
        day = page.locator(detail+"_day").get_by_role("combobox")
        expect(day).to_be_visible(timeout=35000)
        expect(page.get_by_role("combobox",name="行情交易日",exact=True)).to_have_count(1,timeout=35000)
        choose(page,"行情交易日",calendar[-1])
        expect(day).to_have_value(calendar[-1])
        box = page.locator(detail+"_query").get_by_role("textbox")
        box.fill("NO_MATCH")
        box.press("Enter")
        expect(page.get_by_text("该日期和筛选条件下没有证券记录。", exact=True)).to_be_visible()
        box.fill("")
        box.press("Enter")
        expect(page.locator('[data-testid="stDataFrame"]').first).to_be_visible()
        choose(page, "质量视图", "财务与估值")
        expect(page.get_by_text("八项财务与估值共同覆盖", exact=True)).to_be_visible()
        page.get_by_role("radiogroup").get_by_text("因子库", exact=True).click()
        choose(page, "因子库视图", "行情因子与公式")
        choose(page, "公式预览月份", month)
        formula = page.get_by_role("textbox", name="行情因子公式")
        if synthetic:
            page.get_by_role("textbox", name="因子名称").fill("合成截面排名")
            formula.fill("rank(close)")
            page.get_by_role("button", name="保存公式草稿").click()
            expect(page.get_by_text("公式草稿已保存。")).to_be_visible()
            page.reload()
            expect(formula).to_have_value("rank(close)")
        else:
            formula.fill("rank(close_post / lag(close_post, 20) - 1)")
        page.get_by_role("button", name="预览所选月份").click()
        expect(page.get_by_text(month+" 预览 ·", exact=False)).to_be_visible(timeout=75000)
        if synthetic:
            assert not formula_catalog(store.settings, ref), "保存和预览不应登记公式"
            page.get_by_role("button", name="登记并计算全期").click()
            expect(page.get_by_text("已登记公式版本 · ", exact=False)).to_be_visible()
            deadline = monotonic() + 90
            done = page.get_by_text("合成截面排名", exact=False).filter(has_text="已完成")
            while not done.count():
                if monotonic() > deadline:
                    raise AssertionError("合成公式未完成 " + str(formula_catalog(store.settings, ref)))
                page.wait_for_timeout(500)
                page.get_by_role("button", name="刷新公式任务状态").click()
            record, = formula_catalog(store.settings, ref).values()
            assert record["state"] == "complete" and month in record["months"]
            page.get_by_role("radiogroup").get_by_text("数据质量", exact=True).click()
            choose(page, "质量视图", "历史行情因子")
            page.locator(f'button[data-factor="{record["key"]}"][data-month="{month}"]').click()
            expect(page.get_by_text("公式分区 SHA-256 · ", exact=False)).to_be_visible()
        assert not errors, errors
        browser.close()
    print(f"Browser passed {month} drill, source switch and formula preview on {ref['sha256']}; synthetic={synthetic}",
          flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--real", action="store_true", help="Read and preview a published market release")
    args = parser.parse_args()
    main(lambda origin, store: check(origin, store, synthetic=not args.real),
         prepare=None if args.real else fixture)
