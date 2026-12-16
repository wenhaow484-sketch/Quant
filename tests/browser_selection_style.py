"""Opt-in browser checks of the published quarter, signal and holding selectors."""

import json
from urllib.parse import urlencode

import duckdb
from playwright.sync_api import expect, sync_playwright

import browser_record_names as isolated
from browser_research_lab import ROOT, choose
from quant_core.published_experiments import PublicationReader


def check_page(origin, store):
    reader = PublicationReader(store.settings)
    pin = json.loads((ROOT / "config/selection_style_release_v1.json").read_bytes())
    report = reader.json(pin)
    historical = reader.json(report["historical"])
    run = historical["results"]["XGBoost"]["run"]
    control = reader.json(report["inputs"]["size_control"])["comparison"][0]
    before = [(r["id"], r["state"], r["published"]) for r in store.list()]
    with sync_playwright() as playwright, duckdb.connect() as con:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1024})
        page.set_default_timeout(45000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(origin + "/?" + urlencode({"page": "历史回测", "result": f"local/{run}/0"}))
        page.get_by_text("同池基准与模型增量", exact=True).click(timeout=90000)
        page.get_by_text("行业、市值与入选因子归因", exact=True).click(timeout=45000)
        names = list(report["exposure"])
        for quarter, dimension, phase, name in [
            ("2026Q2", "已核准 A 股市值", "全部", names[0]),
            ("2026Q3", "申万一级行业", "0", names[-1]),
        ]:
            choose(page, "风格归因季度", quarter)
            choose(page, "归因维度", dimension)
            choose(page, "风格归因起点", phase)
            choose(page, "持仓暴露账户", name)
            ref = report["exposure"][name]["stats"]
            where_phase = "" if phase == "全部" else " AND phase=?"
            params = [str(reader.file(ref)), quarter] + ([] if phase == "全部" else [int(phase)])
            days = con.execute(
                "SELECT date,avg(market_value/equity) FROM read_parquet(?) "
                "WHERE year(date)::VARCHAR||'Q'||quarter(date)::VARCHAR=?"
                + where_phase
                + " GROUP BY 1 ORDER BY date",
                params,
            ).fetchall()
            expected = f"{quarter} · {dimension} · {name} · 起点 {phase} · {len(days)} 个估值日 · 期末股票仓位 {days[-1][1]:.2%}"
            expect(page.get_by_text(expected, exact=True)).to_be_visible()
            expect(
                page.get_by_text(
                    f"{quarter} 为 {control['quarters'][quarter] * 10000:+.2f} 个基点", exact=False
                )
            ).to_be_visible()
        expect(page.locator('[data-testid="stException"]')).to_have_count(0)
        assert not errors, errors
        browser.close()
    reader.file(pin)
    assert before == [(r["id"], r["state"], r["published"]) for r in store.list()]
    print(
        f"Verified Q2 and Q3, dimensions, phases, two accounts, closing exposures and size control. SHA {pin['sha256']}"
    )


if __name__ == "__main__":
    isolated.main(check_page)
