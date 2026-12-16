"""Read-only coverage navigation in real Chrome with a disposable copy of view preferences."""

import re
from urllib.parse import urlencode

from playwright.sync_api import expect, sync_playwright

from browser_record_names import main
from browser_research_lab import choose
from quant_core.market_factor_store import current_market
from quant_core.published_experiments import PublicationReader
from quant_core.workbench.market import REASON_LABELS, release_refs
from quant_core.workbench.reports import QualityIndex, REASONS, current_finance_version


def check(origin, store):
    current, manifest = current_market(store.settings)
    history = next(ref for key, ref in release_refs(store.settings, current).items() if key != current['sha256'])
    old = PublicationReader(store.settings).json(history)
    month = '2019-07'
    latest = max(manifest['periods'])[:4]
    finance = QualityIndex(store.settings, version=current_finance_version())
    url = origin + '/?' + urlencode({'page': '数据质量'})
    store.save_view('quality/market/latest', {'year': None, 'cell': None})
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel='chrome', headless=True)
        desktop = browser.new_page(viewport={'width': 1440, 'height': 980})
        desktop.goto(url)
        choose(desktop, '质量视图', '历史行情因子')
        year = desktop.get_by_role('combobox', name='时间轴年份')
        expect(year).to_have_value(latest, timeout=35000)
        expect(desktop.get_by_text('月份发布进度', exact=False)).to_be_visible()
        matrix = desktop.get_by_role('table', name='月度因子覆盖时间轴')
        expect(matrix).to_be_visible()
        desktop_y = round(matrix.bounding_box()['y'])
        choose(desktop, '时间轴年份', month[:4])
        # The native input changes before its server callback. Require the actual 2019 data first.
        target = desktop.locator(f'button[data-factor="mom_5"][data-month="{month}"]')
        expect(target).to_be_visible(timeout=35000)
        assert store.view('quality/market/latest')['year'] == month[:4]
        desktop.reload()
        expect(year).to_have_value(month[:4], timeout=35000)
        expect(target).to_be_visible(timeout=35000)
        choose(desktop, '时间轴年份', '全部历史')
        expect(desktop.locator('button[data-factor="mom_5"][data-month="2012-01"]')).to_be_visible()
        desktop.get_by_text('版本与口径', exact=True).click()
        choose(desktop, '行情数据版本', '固定版本 · ' + history['sha256'][:12])
        expect(desktop.get_by_text('行情发布 SHA-256 · ' + history['sha256'])).to_be_visible()
        expect(desktop.get_by_text(f"月份发布进度 {len(old['months'])} / {len(old['periods'])}", exact=True)).to_be_visible()
        desktop.close()

        page = browser.new_page(viewport={'width': 390, 'height': 844}, has_touch=True)
        page.goto(url)
        choose(page, '质量视图', '历史行情因子')
        choose(page, '时间轴年份', month[:4])
        picker = page.get_by_label('查看因子月份', exact=True)
        expect(picker).to_be_visible()
        expect(page.locator('.timeline-surface .scroller')).to_be_hidden()
        picker.select_option('mom_20')
        row = page.locator(f'button[data-pick-month="{month}"]')
        expect(row).to_be_visible()
        assert row.bounding_box()['height'] >= 44
        market_reason = manifest['months'][month]['summary']['mom_20']['reasons']
        reason = next(k for k, amount in market_reason.items() if amount and k != 'valid')
        expect(row).to_have_attribute('aria-label', re.compile(re.escape(REASON_LABELS.get(reason, reason))))
        row.tap()
        expect(page.get_by_role('heading', name='20日动量 · ' + month, exact=True)).to_be_visible()
        expect(page.get_by_text('池内缺失原因 · ', exact=False)).to_contain_text(REASON_LABELS.get(reason, reason))
        expect(page.get_by_role('heading', name='证券日明细')).to_be_visible()
        expect(page.get_by_role('combobox',name='行情交易日')).to_be_visible()
        picker.select_option('mom_5')
        expect(page.get_by_role('heading', name='20日动量 · ' + month)).to_have_count(0)
        expect(picker).to_have_value('mom_5')

        choose(page, '质量视图', '财务与估值')
        expect(page.get_by_role('heading', name='财务与估值覆盖', exact=True)).to_be_visible(timeout=35000)
        choose(page, '时间轴年份', '2021')
        finance_month = '2021-08'
        finance_row = page.locator(f'button[data-pick-month="{finance_month}"]')
        expect(finance_row).to_be_visible(timeout=35000)
        picker.select_option('revenue_yoy')
        finance_row.tap()
        metric = finance.cell(finance_month, 'revenue_yoy')
        reason = next(k for k, amount in metric['why'].items() if amount)
        expect(page.get_by_text(REASONS.get(reason, reason), exact=False).last).to_be_visible()
        expect(page.get_by_role('columnheader', name='缺失原因及证券日数')).to_be_visible()
        selected_day = next(d for d in reversed(finance.days(finance_month, 'revenue_yoy')) if d['why'])
        choose(page, '财务交易日', selected_day['day'])
        missing = finance.missing_securities('revenue_yoy', selected_day)
        expect(page.get_by_text(f"{selected_day['day']} 共 {len(missing):,} 只证券缺失。", exact=False)).to_be_visible()
        code = missing.stock_code.iloc[-1]
        search = page.get_by_role('textbox', name='筛选证券代码或身份')
        search.fill(code)
        search.press('Enter')
        expect(page.get_by_role('cell').filter(has=page.get_by_text(code,exact=True)).first).to_be_visible()
        expect(page.get_by_text('当前匹配 1 只', exact=False)).to_be_visible()
        picker.select_option('mom_5')
        finance_row.tap()
        expect(page.get_by_text('该因子的质量索引只绑定到逐日汇总', exact=False)).to_be_visible()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
        browser.close()
    print(f'Chrome desktop 1440: first matrix y={desktop_y}, latest {latest}, restored {month[:4]}, '
          f'all history and pinned release {history["sha256"][:12]}. Touch 390: market {month}, finance '
          f'{finance_month}, reasons, security filter {code} and summary-only state verified.', flush=True)


if __name__ == '__main__':
    main(check)
