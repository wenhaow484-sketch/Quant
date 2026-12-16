"""只读操作本机已启动的工作台，检查监控展开、切换、刷新与窄屏。"""
import argparse
from urllib.parse import urlencode

from playwright.sync_api import expect, sync_playwright


def run(port, *, check_evidence=False, screenshots=None, check_history=False, check_signals=False, check_support=False):
    url = f"http://127.0.0.1:{port}/?" + urlencode({"page": "数据与运维", "view": "overview"})
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 960})
        page.set_default_timeout(30000)
        page.goto(url)
        panel = page.locator(".st-key-after_close_audit")
        toggle = panel.get_by_text("盘后巡检与补库", exact=True)
        expect(toggle).to_be_visible(timeout=30000)
        refresh = panel.get_by_role("button", name="刷新监控")
        expect(refresh).to_have_count(0)
        toggle.click()
        stamp = panel.get_by_text("只读查询 · 北京时间", exact=False)
        expect(stamp).to_be_visible(timeout=30000)
        expect(panel.get_by_text("上次任务记录", exact=False)).to_be_visible()
        expect(panel.get_by_text("巡检时已登或核全 / 应有", exact=True)).to_be_visible()
        if check_evidence:
            for label in ("盘前检查", "板块历史补库"):
                expect(panel.get_by_text(label, exact=True)).to_be_visible()
            expect(panel.get_by_text("没有买卖指令", exact=False)).to_be_visible()
            expect(panel.get_by_text("旧榜事后核对", exact=False)).to_be_visible()
            expect(panel.get_by_text("研究观察", exact=False)).to_be_visible()
            expect(panel.get_by_text("一手历史报价核对", exact=False)).to_be_visible()
            expect(panel.get_by_text("暂不可核对", exact=False)).to_have_count(0)
            if screenshots:
                page.set_viewport_size({"width": 1440, "height": 2550})
                panel.screenshot(path=str(screenshots/"overview.png"))
                page.set_viewport_size({"width": 1440, "height": 960})
        previous = stamp.inner_text()
        # 时间戳按秒展示，刷新必须确实重新查询。
        page.wait_for_timeout(1100)
        refresh.click()
        expect(stamp).not_to_have_text(previous, timeout=30000)
        expect(stamp).to_be_visible()
        panel.get_by_text("质量与标签", exact=True).click()
        expect(panel.get_by_text("历史分钟质量", exact=True)).to_be_visible(timeout=30000)
        expect(panel.get_by_text("月度收益标签", exact=True)).to_be_visible()
        if check_evidence:
            for label in ("历史补证与复核", "开盘异常日汇总", "后到复权证据", "财务五项", "龙虎榜",
                          "逐分钟对照", "15:00 金额核对", "成交均价核对", "普通分钟独立版", "定向公告线索",
                          "相邻分钟归属"):
                expect(panel.get_by_text(label, exact=True)).to_be_visible()
            expect(panel.get_by_text("暂不可核对", exact=False)).to_have_count(0)
            if check_signals:
                expect(panel.get_by_text("候选与分钟异常的交集", exact=True)).to_be_visible()
                expect(panel.get_by_text("四组前六去重", exact=True)).to_be_visible()
                expect(panel.get_by_text("次日资格另查", exact=False)).to_be_visible()
            if check_support:
                expect(panel.get_by_text("新增分钟跨源核对", exact=False)).to_be_visible()
                expect(panel.get_by_text("未移动成交时间，未放行", exact=False)).to_be_visible()
                supplement = panel.get_by_text("新增普通分钟独立版", exact=False)
                expect(supplement).to_be_visible()
                for item in ("9aefebf79b84", "305 个证券日", "73,200 条", "18,891 条差异",
                             "3,765 / 40,914", "9.2022%", "不用于模拟成交"):
                    expect(supplement).to_contain_text(item)
            if check_history:
                expect(panel.get_by_text("新增历史分钟复核", exact=True)).to_be_visible()
                expect(panel.get_by_text("两种口径价格冲突去重", exact=True)).to_be_visible()
                expect(panel.get_by_text("较早已登记但未计入本次复核", exact=False)).to_be_visible()
            expect(panel.get_by_text("普通分钟笔数", exact=False)).to_be_visible()
            expect(panel.get_by_text("按每股均价复核", exact=False)).to_be_visible()
            expect(panel.get_by_text("整分钟金额超出区间至少百万元", exact=False)).to_be_visible()
            if screenshots:
                page.set_viewport_size({"width": 1440, "height": 2600})
                panel.screenshot(path=str(screenshots/"quality.png"))
                page.set_viewport_size({"width": 1440, "height": 960})
        panel.get_by_text("巡检记录", exact=True).click()
        explain = panel.get_by_text("包含已确认停牌和有依据的财务空值", exact=True)
        expect(explain).to_be_visible(timeout=30000)
        explain.click()
        expect(panel.get_by_role("checkbox")).to_be_checked()
        panel.get_by_text("登记与缺口", exact=True).click()
        expect(stamp).to_be_visible(timeout=30000)
        page.set_viewport_size({"width": 390, "height": 844})
        expect(refresh).to_be_visible()
        assert page.locator('[data-testid="stMainBlockContainer"]').evaluate(
            "(el) => el.scrollWidth <= el.clientWidth + 1")
        toggle.click()
        expect(refresh).to_have_count(0, timeout=30000)
        expect(page.get_by_test_id("stException")).to_have_count(0)
        browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8501)
    parser.add_argument("--check-evidence", action="store_true", help="检查已发布补证与盘前拒发结果")
    parser.add_argument("--check-history", action="store_true", help="检查单独发布的新增分钟复核")
    parser.add_argument("--check-signals", action="store_true", help="检查候选与分钟异常的交集")
    parser.add_argument("--check-support", action="store_true", help="检查首段新增历史的独立交叉证据")
    args = parser.parse_args()
    run(args.port, check_evidence=args.check_evidence or args.check_history or args.check_signals or args.check_support,
        check_history=args.check_history, check_signals=args.check_signals, check_support=args.check_support)
