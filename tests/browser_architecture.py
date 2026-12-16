"""Headless acceptance on a disposable preference copy. Never requests training, collection or backtests."""

from __future__ import annotations

import json
import re
from time import perf_counter
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import expect, sync_playwright

from browser_record_names import ROOT, main

OUTPUT = ROOT / ".tmp" / "browser-architecture"


def check(origin, store):
    before = [(r["id"], r["state"], r["published"]) for r in store.list()]
    OUTPUT.mkdir(exist_ok=True, parents=True)
    measured = {}
    with sync_playwright() as pw:
        chrome = pw.chromium.launch(channel="chrome", headless=True)
        page = chrome.new_page(viewport={"width": 1440, "height": 940}, reduced_motion="reduce")
        page.route(
            "**/*",
            lambda route: route.continue_() if route.request.url.startswith(origin + "/") else route.abort(),
        )
        page.set_default_timeout(25000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def visit(page_name, **kw):
            page.goto(origin + "/?" + urlencode(dict(page=page_name, **kw)))

        def text(label):
            return page.get_by_text(label, exact=True).first

        def params():
            return {k: v[0] for k, v in parse_qs(urlsplit(page.url).query).items()}

        def snapshot(name):
            page.wait_for_timeout(350)
            expect(page.locator('[data-testid="stException"]')).to_have_count(0)
            page.screenshot(path=OUTPUT / (name + ".png"))
            width = page.evaluate("() => [document.documentElement.scrollWidth, window.innerWidth]")
            if width[0] > width[1] + 1:
                raise AssertionError((name, width))
            print(name, params(), flush=True)

        def wait(name, action, expected):
            start = perf_counter()
            action()
            expected.wait_for(state="visible")
            elapsed = round(1000 * (perf_counter() - start))
            measured.setdefault(name, []).append(elapsed)
            print(name, elapsed, flush=True)

        def nav(name):
            page.locator(".st-key-workbench_page").get_by_text(name, exact=True).click()

        def choose(label):
            field = page.get_by_role("combobox", name=re.compile(label)).first
            field.click()
            options = page.get_by_role("option")
            options.filter(has_not_text=re.compile("Select all|全选")).first.click()
            page.keyboard.press("Escape")

        try:
            wait("today", lambda: visit("今日决策"), text("查看前十 →"))
            snapshot("today")
            wait("detail", lambda: text("查看前十 →").click(), text("今日前十"))
            snapshot("detail")
            choices = page.locator(".st-key-closing_picks_pool label")
            choices.last.click()
            page.get_by_text("昨日收益", exact=True).click()
            page.wait_for_function("new URLSearchParams(location.search).get('panel')==='昨日收益'")
            pool = params()["pool"]
            page.reload()
            expect(text("昨日收益")).to_be_visible()
            expect(
                page.locator(".st-key-closing_picks_panel input:checked").locator("../..")
            ).to_contain_text("昨日收益")
            assert params()["pool"] == pool
            text("← 返回策略总览").click()
            expect(text("查看前十 →")).to_be_visible()
            for label in ("我的持仓", "昨日收益") * 3:
                expect(text("查看前十 →")).to_be_visible()
                page.get_by_role("button", name=label, exact=True).click()
                expect(page.get_by_role("radio", name=label, exact=True)).to_be_checked()
                page.wait_for_function(
                    "label => new URLSearchParams(location.search).get('panel') === label", arg=label
                )
                assert params()["pool"] == "main_chinext"
                text("← 返回策略总览").click()
            wait("factors", lambda: nav("因子研究"), text("单因子准入"))
            text("单因子准入").click()
            expect(page.get_by_role("combobox", name="并排比较因子")).to_be_visible()
            choose("并排比较因子")
            page.wait_for_function("!!new URLSearchParams(location.search).get('compare')")
            assert len(params()["compare"].split(",")) == 1
            choose("并排比较因子")
            page.wait_for_function("new URLSearchParams(location.search).get('compare')?.includes(',')")
            snapshot("factors")
            chosen = params()["compare"]
            assert len(chosen.split(",")) == 2
            page.reload()
            expect(page.get_by_role("combobox", name="并排比较因子")).to_be_visible()
            assert params()["compare"] == chosen
            page.locator(".st-key-library_views").get_by_text("行情公式", exact=True).click()
            expect(page.get_by_role("button", name="预览所选月份")).to_be_visible()
            snapshot("formulas")
            page.get_by_text("已发布行情因子 ·", exact=False).first.click()
            expect(page.get_by_role("table").filter(has_text="池内覆盖率").first).to_be_visible()
            text("财务与冻结").click()
            expect(page.get_by_role("combobox", name="查找财务或冻结因子")).to_be_visible()
            text("组成与使用条件").click()
            expect(text("可用时点")).to_be_visible()
            page.get_by_text("全部因子 ·", exact=False).first.click()
            expect(page.get_by_role("table").filter(has_text="覆盖率").first).to_be_visible()
            wait("lab", lambda: nav("实验与回测"), page.locator(".st-key-page_experiments").first)
            if page.get_by_role("button", name="返回实验目录").count():
                page.get_by_role("button", name="返回实验目录").first.click()
            text("发布对比").click()
            expect(text("跨实验对比")).to_be_visible()
            choose("已发布账户")
            page.wait_for_function("!!new URLSearchParams(location.search).get('runs')")
            assert len(params()["runs"].split(",")) == 1
            picker = page.locator("details").filter(has=text("选择对照账户"))
            if not picker.evaluate("el => el.open"):
                text("选择对照账户").click()
            choose("已发布账户")
            page.wait_for_function("new URLSearchParams(location.search).get('runs')?.includes(',')")
            expect(page.locator(".research-evidence")).to_be_visible()
            snapshot("comparison")
            text("显示全部参数").click()
            text("核对完整参数与版本").click()
            expect(page.get_by_test_id("stJson")).to_be_visible()
            expect(page.locator(".research-evidence")).to_have_count(1)
            runs = params()["runs"]
            assert len(runs.split(",")) == 2
            page.reload()
            expect(page.locator(".research-evidence")).to_be_visible()
            assert params()["runs"] == runs
            expect(picker).not_to_have_attribute("open", "")
            text("选择对照账户").click()
            expect(page.get_by_role("combobox", name="已发布账户")).to_be_visible()
            text("容量组合").click()
            page.wait_for_function("new URLSearchParams(location.search).get('view')==='capacity'")
            expect(page.locator(".research-evidence").filter(has_text="开发集")).to_have_count(
                1, timeout=25000
            )
            expect(page.locator(".research-evidence")).to_have_count(1)
            snapshot("capacity")
            for panel in ("中性检验", "资金与成交", "净值曲线", "版本与口径", "同规模对照"):
                group = page.get_by_role("radiogroup", name="研究明细")
                group.get_by_text(panel, exact=True).click()
                expect(group.get_by_role("radio", name=panel)).to_be_checked()
                expect(page.get_by_test_id("stException")).to_have_count(0)
                if panel == "版本与口径":
                    expect(page.get_by_text("冻结输入清单 SHA-256", exact=False)).to_be_visible()
                elif panel == "净值曲线":
                    expect(page.get_by_text("净值曲线对照", exact=False)).to_be_visible()
                else:
                    expect(page.get_by_test_id("stDataFrame")).to_have_count(1)
            page.go_back()
            expect(text("跨实验对比")).to_be_visible()
            assert params()["runs"] == runs
            page.go_forward()
            expect(page.get_by_text("容量组合", exact=True).first).to_be_visible()
            page.wait_for_function("new URLSearchParams(location.search).get('view')==='capacity'")
            text("股票趋势").click()
            expect(text("仅主板")).to_be_visible(timeout=15000)
            assert params()["view"] == "trends"
            expect(page.get_by_role("radio", name="股票趋势")).to_be_checked()
            text("仅主板").click()
            expect(page.locator(".research-evidence").filter(has_text="成交容量")).to_have_count(1)
            text("3 万元").click()
            expect(page.locator(".research-evidence").filter(has_text="未设同资金对照")).to_have_count(1)
            expect(page.locator(".research-evidence")).to_have_count(1)
            text("全部指标").click()
            snapshot("trend")
            wait("operations", lambda: nav("数据与运维"), text("交易日明细"))
            snapshot("operations")
            jump = page.get_by_role("button", name=re.compile("核对最近异常"))
            if jump.count():
                jump.first.click()
                page.wait_for_function("new URLSearchParams(location.search).get('coverage_audit')==='1'")
                snapshot("issue")
                day = params()["coverage_day"]
                page.reload()
                expect(text("交易日明细")).to_be_visible()
                assert params()["coverage_day"] == day
            visit("因子库", view="closing-picks")
            expect(text("今日前十")).to_be_visible()
            visit("研究实验", view="capacity")
            expect(text("容量组合")).to_be_visible()
            page.set_viewport_size({"width": 390, "height": 844})
            for name, title, marker in (
                ("data", "数据质量", "交易日明细"),
                ("home", "今日决策", "查看前十 →"),
                ("factor", "因子库", "显示指标"),
                ("labs", "研究实验", "跨实验对比"),
            ):
                view = {"factor": {"view": "admission"}, "labs": {"view": "published", "runs": runs}}.get(
                    name, {}
                )
                visit(title, **view)
                expect(text(marker)).to_be_visible()
                snapshot(name + "_mobile")
            assert not errors, errors
            assert [(r["id"], r["state"], r["published"]) for r in store.list()] == before
        except Exception:
            page.screenshot(path=OUTPUT / "failure.png")
            print(page.url, page.locator("body").inner_text()[:1050], errors, flush=True)
            raise
        finally:
            chrome.close()
    (OUTPUT / "times.json").write_text(json.dumps(measured), encoding="utf8")


if __name__ == "__main__":
    main(check)
