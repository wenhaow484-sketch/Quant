"""Opt-in browser check of a real order, its source stock, an absent stock and a frozen model."""

import json
from urllib.parse import urlencode

import duckdb
from playwright.sync_api import expect, sync_playwright

import browser_record_names as isolated
from browser_research_lab import ROOT, choose
from quant_core.published_experiments import PublicationReader
from quant_core.stock_names import annotate, names_for_display


def check_page(origin, store):
    reader = PublicationReader(store.settings)
    release = reader.json(json.loads((ROOT / "config/security_attribution_release_v1.json").read_bytes()))
    run_id = reader.json(release["historical"])["results"]["XGBoost"]["run"]
    item = store.result(run_id)["results"][0]
    orders = str(reader.file(item["account"]["outputs"]["orders"]))
    with duckdb.connect() as con:
        day, code, count = con.execute(
            "SELECT signal_date, stock_code, count(*) FROM read_parquet(?) WHERE side='buy' "
            "GROUP BY 1,2 ORDER BY signal_date DESC, stock_code LIMIT 1",
            [orders],
        ).fetchone()
        day = str(day)[:10]
        total = con.execute(
            "SELECT count(*) FROM read_parquet(?) WHERE signal_date=? AND stock_code=?",
            [orders, day, code],
        ).fetchone()[0]
    assert total >= count > 0
    financial_pins = json.loads((ROOT / "config/financial_review_release_v1.json").read_bytes())
    financial_sample = reader.json(financial_pins["quarterly_review"])
    financial_delta = reader.json(financial_pins["accrual"])["paired"]["mean_daily_net_difference"]
    before = [(r["id"], r["state"], r["published"]) for r in store.list()]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 1400, "height": 1050})
        page.set_default_timeout(45000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def open_scores(link):
            page.goto(origin + "/?" + urlencode({"page": "模型研究", "result": link}))
            disclosure = page.locator("details").filter(has=page.get_by_text("逐日预测分数", exact=True))
            disclosure.wait_for()
            if disclosure.get_attribute("open") is None:
                page.get_by_text("逐日预测分数", exact=True).click()
            return page.get_by_role("textbox", name="按股票代码查询")

        stock = open_scores(f"local/{run_id}/0")
        choose(page, "预测月份", day[:7])
        choose(page, "信号日", day)
        stock.fill(code)
        stock.press("Enter")
        expect(
            page.get_by_text(
                annotate(code, names_for_display(store.settings)) + f" · {day} · 稳定身份", exact=False
            )
        ).to_be_visible()
        expect(page.get_by_text(f"信号对应原始订单 {total} 笔", exact=False)).to_be_visible()
        expect(page.get_by_text("报告期 ", exact=False).last).to_be_visible()
        expect(page.get_by_text("发布文件 SHA-256", exact=True)).to_be_visible()
        stock.fill("999999.SH")
        stock.press("Enter")
        expect(
            page.get_by_text(f"999999.SH（简称待核） 在 {day} 的冻结量价分区没有记录。", exact=True)
        ).to_be_visible()
        stock = open_scores("frozen/price_volume_v1/M0")
        stock.fill("000001.SZ")
        stock.press("Enter")
        expect(page.get_by_text("该冻结量价模型未登记财务发布。", exact=True)).to_be_visible()
        expect(page.get_by_text("按原契约复算排名", exact=False)).to_be_visible()
        expect(page.locator('[data-testid="stException"]')).to_have_count(0)
        page.get_by_role("button", name="实验目录", exact=True).click()
        page.get_by_text("历史档案", exact=True).click()
        topics = page.locator("details").filter(has=page.get_by_text("历史研究专题", exact=True)).first
        if topics.get_attribute("open") is None:
            page.get_by_text("历史研究专题", exact=True).click()
        page.get_by_text("财务因子增量实验", exact=True).click()
        for key, title in [("forward", "供应商到公告"), ("reverse", "公告到供应商")]:
            source = financial_sample["arms"][key]
            sample_row = page.get_by_role("row").filter(has_text=title)
            expect(sample_row).to_be_visible()
            cells = sample_row.locator("td").all_text_contents()
            assert int(cells[0]) == source["packages"] and int(cells[1]) == source["judgeable"]["n"], cells
            assert int(cells[-1]) == source["material"]["n"] and int(cells[-2]) == source["unknown"]["n"], (
                cells
            )
        expect(page.get_by_text(f"{financial_delta * 10000:+.2f} 个基点", exact=True)).to_be_visible()
        for name in ("quarterly_review", "accrual"):
            expect(
                page.get_by_text("发布 SHA-256 · " + financial_pins[name]["sha256"], exact=True)
            ).to_be_visible()
            reader.file(financial_pins[name])
        assert not errors, errors
        browser.close()
    assert before == [(r["id"], r["state"], r["published"]) for r in store.list()]
    print(
        f"Verified {day} {code}, {total} source orders, missing security, frozen version; {len(before)} runs unchanged."
    )


if __name__ == "__main__":
    isolated.main(check_page)
