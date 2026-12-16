"""Opt-in Chrome acceptance of market coverage, monthly drilldown and formula publication."""

import argparse
from time import monotonic
from urllib.parse import urlencode

from playwright.sync_api import expect, sync_playwright

from browser_record_names import main
from browser_research_lab import choose
from quant_core.market_factor_store import KIND, current_market, update_pointer
from quant_core.market_formula_store import formula_catalog
from quant_core.market_seam_audit import load_audit
from test_market_factor_view import fixture
from quant_core.workbench.market import release_refs


def check_new_publication(browser, page, store, ref, previous):
    """Advance only a synthetic release while both follow and pinned tabs are open."""
    version = "行情数据版本"
    def stamp(digest):
        return "行情发布 SHA-256 · " + digest
    url = page.url
    fixed = browser.new_page()
    try:
        fixed.goto(url)
        fixed.get_by_text("版本与口径", exact=True).click()
        choose(fixed, version, "固定版本 · " + previous["sha256"][:12])
        expect(fixed.get_by_text(stamp(previous["sha256"]), exact=True)).to_be_visible()
        choose(page, "时间轴年份", "2019")
        cell = page.locator('button[data-factor="mom_20"][data-month="2019-07"]')
        expect(cell).to_have_text("待发布")
        cell.click()
        expect(page.get_by_role("status").get_by_text("Core 已验收，因子待发布", exact=True)).to_be_visible()

        update_pointer(store.settings.reports / KIND / "current.json", ref)
        expect(page.get_by_text(stamp(ref["sha256"]), exact=True)).to_be_visible(timeout=65000)
        expect(page.get_by_role("combobox", name="时间轴年份")).to_have_value("2019")
        expect(cell).to_have_text("75%")
        expect(cell).to_have_attribute("aria-pressed", "true")
        expect(page.get_by_role("heading", name="20日动量 · 2019-07", exact=True)).to_be_visible()
        expect(page.get_by_text("75.00%", exact=True).first).to_be_visible()

        choose(fixed, "时间轴年份", "2019")
        expect(fixed.get_by_text(stamp(previous["sha256"]), exact=True)).to_be_visible()
        expect(fixed.locator('button[data-factor="mom_20"][data-month="2019-07"]')).to_have_text("待发布")
        choose(fixed, version, "自动跟随最新发布")
        expect(fixed.get_by_text(stamp(ref["sha256"]), exact=True)).to_be_visible()
    finally:
        fixed.close()


def check(origin, store, *, synthetic):
    ref, body = current_market(store.settings)
    month = "2019-07" if "2019-07" in body["months"] else min(body["months"])
    if synthetic:
        refs = release_refs(store.settings, ref)
        previous, = (r for r in refs.values() if r != ref)
        update_pointer(store.settings.reports / KIND / "current.json", previous)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 1400, "height": 1040})
        page.set_default_timeout(35000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(origin + "/?" + urlencode({"page": "数据质量"}))
        choose(page, "质量视图", "历史行情因子")
        page.get_by_text("版本与口径", exact=True).click()
        if synthetic:
            expect(page.get_by_role("combobox", name="行情数据版本")).to_have_value("自动跟随最新发布")
            check_new_publication(browser, page, store, ref, previous)
        else:
            choose(page, "行情数据版本", "固定版本 · " + ref["sha256"][:12])
        expect(page.get_by_text("行情发布 SHA-256 · " + ref["sha256"], exact=True)).to_be_visible()
        choose(page, "时间轴年份", "全部历史")
        expect(page.locator('button[data-factor="mom_5"][data-month="2012-01"]')).to_have_count(1)
        selection = "latest" if synthetic else ref["sha256"]
        choose(page, "时间轴年份", month[:4])
        page.locator(f'button[data-factor="mom_20"][data-month="{month}"]').click()
        expect(page.get_by_role("heading", name="20日动量 · "+month, exact=True)).to_be_visible()
        if (seams := body.get("sources", {}).get("market_seams")) and month=="2019-07":
            page.get_by_text("月份来源与核验", exact=True).click()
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
        detail = f".st-key-market_detail_{selection}_mom_5_{month}"
        choose(page,"行情交易日",calendar[-1],container=page.locator(detail+"_day"))
        box = page.locator(detail+"_query").get_by_role("textbox")
        box.fill("NO_MATCH")
        box.press("Enter")
        expect(page.get_by_text("该日期和筛选条件下没有证券记录。", exact=True)).to_be_visible()
        box.fill("")
        box.press("Enter")
        expect(page.locator('[data-testid="stDataFrame"]').first).to_be_visible()
        choose(page, "质量视图", "财务与估值")
        expect(page.get_by_text("八项财务与估值共同覆盖", exact=True)).to_be_visible()
        page.get_by_role("radiogroup",name="工作台导航").get_by_text("因子研究", exact=True).click()
        choose(page, "因子库视图", "行情因子与公式")
        if synthetic:
            # History advanced its own pointer. The open editor is still pinned to the older inputs.
            pinned = "历史版本 · " + previous["sha256"][:12]
            expect(page.get_by_role("combobox", name="行情数据版本")).to_have_value(pinned)
            choose(page, "行情数据版本", "最新已发布 · " + ref["sha256"][:12])
        choose(page, "公式预览月份", month)
        formula = page.get_by_role("textbox", name="行情因子公式")
        if synthetic:
            page.get_by_role("textbox", name="因子名称").fill("合成截面排名")
            formula.fill("rank(close)")
            page.get_by_role("button", name="历史行情覆盖与早期验收").click()
            expect(page.get_by_role("heading", name="行情因子覆盖时间轴", exact=True)).to_be_visible()
            expect(formula).to_have_count(0)
            choose(page, "时间轴年份", "2019")
            expect(page.locator('button[data-factor="mom_5"][data-month="2019-07"]')).to_be_visible()
            page.get_by_role("button", name="← 返回行情公式").click()
            expect(formula).to_have_value("rank(close)")
            expect(page.get_by_role("textbox", name="因子名称")).to_have_value("合成截面排名")
            expect(page.get_by_role("combobox", name="公式预览月份")).to_have_value(month)
            assert not formula_catalog(store.settings, ref)
            draft = store.workspace / "market_formula_draft.json"
            assert not draft.exists(), "在历史页来回切换不能自动保存"
            choose(page, "行情数据版本", pinned)
            page.get_by_role("button", name="历史行情覆盖与早期验收").click()
            expect(formula).to_have_count(0)
            expect(page.get_by_role("heading", name="行情因子覆盖时间轴", exact=True)).to_be_visible()
            page.get_by_role("button", name="← 返回行情公式").click()
            expect(page.get_by_role("combobox", name="行情数据版本")).to_have_value(pinned)
            expect(formula).to_have_value("rank(close)")
            choose(page, "行情数据版本", "最新已发布 · " + ref["sha256"][:12])
            choose(page, "公式预览月份", month)
            page.get_by_role("button", name="保存公式草稿").click()
            expect(page.get_by_text("公式草稿已保存。")).to_be_visible()
            assert draft.is_file()
            page.reload()
            expect(formula).to_have_value("rank(close)")
            page.get_by_role("button", name="预览所选月份").click()
            expect(page.get_by_text("未复权名义股价", exact=False)).to_be_visible()
            assert not formula_catalog(store.settings, ref)
            formula.fill("rank(close_post / open_post - 1)")
        else:
            formula.fill("rank(close_post / lag(close_post, 20) - 1)")
        page.get_by_role("button", name="预览所选月份").click()
        expect(page.get_by_text(month+" 预览 ·", exact=False)).to_be_visible(timeout=75000)
        if synthetic:
            assert not formula_catalog(store.settings, ref), "保存和预览不应登记公式"
            page.get_by_role("button", name="登记并计算全期").click()
            expect(page.get_by_text("已登记公式版本 · ", exact=False)).to_be_visible()
            page.get_by_text("已登记公式 · ", exact=False).first.click()
            deadline = monotonic() + 90
            done = page.get_by_text("合成截面排名", exact=False).filter(has_text="已完成")
            while not done.count():
                if monotonic() > deadline:
                    raise AssertionError("合成公式未完成 " + str(formula_catalog(store.settings, ref)))
                page.wait_for_timeout(500)
                page.get_by_role("button", name="刷新公式任务状态").click()
            record, = formula_catalog(store.settings, ref).values()
            assert record["state"] == "complete" and month in record["months"]
            page.get_by_role("radiogroup",name="工作台导航").get_by_text("数据与运维", exact=True).click()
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
