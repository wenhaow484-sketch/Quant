"""Verify the stage selector against the published monthly acceptance ledger."""

import json
from urllib.parse import urlencode

from playwright.sync_api import expect, sync_playwright

import browser_record_names as isolated
from browser_research_lab import ROOT, choose
from quant_core.published_experiments import PublicationReader
from quant_core.early_history_live import load_live


def check_page(origin, store):
    reader = PublicationReader(store.settings)
    refs = json.loads((ROOT / "config/early_history_release_v1.json").read_bytes())
    plan, result = (reader.json(refs[key]) for key in ("plan", "open"))
    assert result["plan"] == plan["fingerprint"]
    before = [(r["id"], r["state"], r["published"]) for r in store.list()]
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 1400, "height": 1020})
        page.set_default_timeout(40000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(origin + "/?" + urlencode({"page": "数据质量"}))
        choose(page, "质量视图", "历史行情因子")
        page.get_by_text("早期行情分期验收", exact=True).click(timeout=80000)
        choose(page, "早期行情版本", "冻结验收")
        expect(page.get_by_text("冻结验收 · 开盘验收 " + refs["open"]["sha256"], exact=False)).to_be_visible()
        for label in ["2018–2020", "2015–2017", "2012–2014", "2021 接缝种子"]:
            choose(page, "历史回补阶段", label)
            start = int(label[:4])
            periods = [
                t["period"]
                for t in plan["tasks"]
                if t["kind"] == "month" and start <= int(t["period"][:4]) <= min(start + 2, 2021)
            ]
            released = [result["monthly"][m] for m in periods if m in result["monthly"]]
            n = sum(bool(row["financial_pass"] and row["coverage_complete"]) for row in released)
            days = sum(row["verified_open"] for row in released)
            expected = f"{label} 阶段已核验 {n} / {len(periods)} 个月，核准 {days:,} 个证券日的复权开盘。"
            expect(page.get_by_text(expected, exact=True)).to_be_visible()
        choose(page, "早期行情版本", "最新已校验")
        current = load_live(reader, refs)
        live_pins = current["refs"]
        expect(
            page.get_by_text("最新已校验 · 开盘验收 " + live_pins["open"]["sha256"], exact=False)
        ).to_be_visible()
        choose(page, "历史回补阶段", "2018–2020")
        span = {
            t["period"]
            for t in plan["tasks"]
            if t["kind"] == "month" and "2018-01" <= t["period"] < "2021-01"
        }
        cores = set(current["progress"]["months"]) | set(current["open"]["monthly"])
        quotes = set(current["windows"]) | {
            m for m, obj in (current["labels"] or {}).get("months", {}).items() if obj["state"] == "COMPLETED"
        }
        expected = f"Core 已发布 {len(cores & span)} 个月 · 跨月报价标签已发布 {len(quotes & span)} 个月 · 正式研究准入 0 个月"
        expect(page.get_by_text(expected, exact=True)).to_be_visible()
        audits = [
            row["rules"] for m, row in current["open"]["monthly"].items() if m in span and "rules" in row
        ]
        if audits:
            observed = sum(r["rows"] for r in audits)
            expect(
                page.get_by_text(f"涨跌停价核对 · {len(audits)} 个月已发布 · {observed:,} 行行情", exact=True)
            ).to_be_visible()
        for month in set(current["windows"]) & span:
            expect(
                page.get_by_text(
                    f"{month} 窗口 SHA-256 · " + live_pins["windows"][month]["sha256"], exact=True
                )
            ).to_be_visible()
        review_pin = json.loads((ROOT / "config/early_201907_review_v1.json").read_bytes())
        reviewed_month = current["open"]["monthly"].get(review_pin["period"])
        if (
            reviewed_month
            and reader.json(reviewed_month["base_core"]["quality"]).get("lifecycle_addendum")
            == review_pin["addendum"]
        ):
            review = reader.json(review_pin["review"])
            page.get_by_text(f"{review['period']} 报价与停牌冲突复核", exact=True).click()
            row_table = page.locator("table").filter(has_text="隔离摘牌后占位报价")
            for item in review["rows"]:
                expect(row_table.get_by_role("row").filter(has_text=item["trade_date"])).to_contain_text(
                    item["stock_code"]
                )
            expect(
                page.get_by_text("报价冲突复核 SHA-256 · " + review_pin["review"]["sha256"], exact=True)
            ).to_be_visible()
            expect(page.get_by_role("link", name=review["exchange_notice"]["title"])).to_have_attribute(
                "href", review["exchange_notice"]["url"]
            )
        for ref in refs.get("seams", []):
            seam = reader.json(ref)
            if seam["left"] not in span or not seam["passed"]:
                continue
            close = reader.json(seam["close_bridge"])["aggregate_comparison"]
            proofs = [reader.json(item) for item in seam["open_proofs"]]
            expect(
                page.get_by_text(
                    f"{seam['left']} → {seam['right']} · {len(proofs)} 组独立报价 · 核验 {close['expected_keys']:,} 个证券日",
                    exact=False,
                )
            ).to_be_visible()
            diffs = [
                max(p["maximum_price_differences"][column] for p in proofs)
                for column in ("open_post", "close_post")
            ]
            expect(
                page.get_by_text(f"后复权开盘最大差值 {diffs[0]:g}，收盘最大差值 {diffs[1]:g}", exact=False)
            ).to_be_visible()
            expect(page.get_by_text("跨月接缝 SHA-256 · " + ref["sha256"], exact=True)).to_be_visible()
        choose(page, "质量视图", "财务与估值")
        expect(page.get_by_text("早期财务输入覆盖", exact=True)).to_be_visible()
        expect(page.locator('[data-testid="stException"]')).to_have_count(0)
        assert not errors, errors
        browser.close()
    for key in ("plan", "open"):
        reader.file(refs[key])
    assert before == [(r["id"], r["state"], r["published"]) for r in store.list()]
    print(
        "Verified frozen and live Core, opens, labels and admission for all stages.",
        refs["open"]["sha256"],
        live_pins["open"]["sha256"],
        live_pins["progress"]["sha256"],
    )


if __name__ == "__main__":
    isolated.main(check_page)
