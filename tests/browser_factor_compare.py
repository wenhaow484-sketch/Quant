"""Compare real published factors, restore a table row, and follow the bound experiment."""
import re
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import expect, sync_playwright

from browser_record_names import main
from quant_core.factor_mining import release
from quant_core.published_experiments import PublicationReader
from ui.mining_library import published_comparison
from ui.study_catalog import Catalog


def check(origin, store):
    ref, rec = release(store.settings)
    compared = published_comparison(store.settings, PublicationReader(store.settings), rec, ref)
    url = origin + '/?' + urlencode({'page': '因子库', 'view': 'admission'})
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel='chrome', headless=True)
        page = browser.new_page(viewport={'width': 1400, 'height': 900})
        page.set_default_timeout(45000)
        page.goto(url)
        table = page.get_by_role('table', name=re.compile('确认期 .* 因子比较'))
        rows = table.locator('tbody tr')
        expect(rows).to_have_count(len(rec['admitted']))
        score = lambda k: min(rec['factors'][k]['confirm'][metric] for metric in ('ic', 'rank_ic'))
        expected = sorted(rec['admitted'], key=lambda k: (-score(k), k))
        assert rows.evaluate_all('(rows) => rows.map(row => row.dataset.factor)') == expected
        first, second = expected[0], expected[-1]
        table.get_by_role('button', name=rec['factors'][first]['name'], exact=True).click()
        expect(page.locator('.factor-focus h3')).to_have_text(rec['factors'][first]['name'])
        terms = page.locator('table.evidence-table').nth(1)
        expect(terms.locator('tr.chosen')).to_contain_text('锁定')
        for cell in rec['screen_cells']:
            if cell['factor'] == first:
                number = sum(a['horizon'] == cell['horizon'] for a in compared['accounts'])
                expect(terms.locator('tbody tr').filter(has=page.get_by_role('rowheader', name=f'{cell["horizon"]} 日', exact=True))).to_contain_text(
                    f'{number} 个账户' if number else '未发布')
        page.get_by_role('button', name='返回因子比较').click()
        expect(rows).to_have_count(len(expected))
        table.get_by_role('button', name='确认期 IC', exact=True).click()
        expect(table.locator('th.col-ic')).to_have_attribute('aria-sort', 'descending')
        row = table.locator(f'tr[data-factor="{second}"]')
        btn = row.get_by_role('button')
        btn.focus()
        btn.scroll_into_view_if_needed()
        get_top = "e => [e.closest('.scroll').scrollTop, document.querySelector('[data-testid=stMain]').scrollTop]"
        before = row.evaluate(get_top)
        assert before[0] > 0, before
        btn.press('Enter')
        expect(page.locator('.factor-focus h3')).to_have_text(rec['factors'][second]['name'])
        page.get_by_role('button', name='返回因子比较').click()
        expect(table.locator('th.col-ic')).to_have_attribute('aria-sort', 'descending')
        expect(btn).to_be_focused()
        after = row.evaluate(get_top)
        assert max(abs(a-b) for a, b in zip(before, after)) < 8, (before, after)
        filters = page.get_by_role('radiogroup', name='准入状态')
        filters.get_by_text(re.compile('^后续两段都过线')).click()
        count = int(filters.get_by_text(re.compile('^后续两段都过线')).inner_text().split()[-1])
        expect(rows).to_have_count(count)
        filters.get_by_text(re.compile('^未过线')).click()
        expect(rows.first).to_contain_text('未过线')
        page.get_by_role('textbox', name='查找因子').fill('无此名称123')
        page.get_by_role('textbox', name='查找因子').press('Enter')
        expect(page.get_by_text('没有匹配的因子。', exact=False)).to_be_visible()
        page.get_by_text('同期限模型与扣费账户', exact=True).click()
        page.get_by_role('button', name='打开本次研究实验').click()
        expect(page.get_by_role('heading', name=Catalog(store).studies[compared['study']]['name'], exact=True)).to_be_visible(timeout=60000)
        assert parse_qs(urlsplit(page.url).query)['study'] == [compared['study']]
        mobile = browser.new_page(viewport={'width': 390, 'height': 844}, is_mobile=True)
        mobile.goto(url)
        query = mobile.get_by_role('textbox', name='查找因子')
        query.fill('')
        query.press('Enter')
        mobile.get_by_role('radiogroup', name='准入状态').get_by_text(re.compile('^已入库')).click()
        mobile_table = mobile.locator('table.factor-compare')
        expect(mobile_table.locator('tbody tr')).to_have_count(len(expected))
        assert mobile_table.evaluate('e => e.closest(".scroll").scrollWidth <= e.closest(".scroll").clientWidth + 1')
        mobile_table.get_by_role('button', name=rec['factors'][first]['name'], exact=True).click()
        expect(mobile.locator('.factor-focus h3')).to_have_text(rec['factors'][first]['name'])
        browser.close()


if __name__ == '__main__':
    main(check)
