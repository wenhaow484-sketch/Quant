"""Opt-in real Chrome acceptance. The personal holdings editor uses a disposable workspace."""
from urllib.parse import urlencode
import re

from playwright.sync_api import expect, sync_playwright

from browser_record_names import main
from browser_research_lab import choose
from quant_core.closing_holdings import holdings_as_of
from quant_core.closing_selection import latest, read_day, read_ranks
from quant_core.stock_pools import FULL, MAIN, LABELS
from quant_core.stock_names import names_for_display
from ui.closing_selection import signed


def check(origin, store):
    archive = latest(store.settings,MAIN)
    day = archive['as_of']
    signal, review = read_day(store.settings, archive, day)
    previous = review['signal_date']
    ranks = read_ranks(store.settings, signal)
    outside = ranks.iloc[4].stock_code
    names = names_for_display(store.settings)
    full, _ = read_day(store.settings,latest(store.settings,FULL),day)
    all_ranks = read_ranks(store.settings,full)
    star = all_ranks.loc[all_ranks.stock_code.str.startswith('688'),'stock_code'].iloc[0]
    moved = next((r['stock_code'] for r in review['rows'] if r['rank']<=4 and
                  r['stock_code'] in set(ranks.loc[ranks['rank'].gt(4),'stock_code'])), None)
    url = origin + '/?' + urlencode(dict(page='因子库', view='closing-picks'))
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel='chrome', headless=True)
        for width in (1440, 390):
            page = browser.new_page(viewport=dict(width=width,height=900))
            page.goto(url)
            expect(page.get_by_role('heading',name='低成交金额 · 盘后选股')).to_be_visible(timeout=35000)
            def cell(code):
                return page.get_by_role('cell',name=re.compile(re.escape(code)+r'\s*（'+re.escape(names[code])+r'）'))
            pools = page.get_by_role('radiogroup',name='股票池',exact=True)
            for row in signal['top']:
                expect(cell(row['stock_code'])).to_be_visible()
            page.get_by_text('复制前十代码',exact=True).click()
            expect(page.locator('pre').filter(has_text=signal['top'][0]['stock_code'])).to_have_text(
                '\n'.join(r['stock_code'] for r in signal['top']))
            page.get_by_text('复制前十代码',exact=True).click()
            pools.get_by_text(LABELS[FULL],exact=True).click()
            for row in full['top']:
                expect(cell(row['stock_code'])).to_be_visible()
            pools.get_by_text(LABELS[MAIN],exact=True).click()
            expect(cell(star)).to_have_count(0)
            group = page.get_by_role('radiogroup',name='盘后明细')
            group.get_by_text('昨日收益',exact=True).click()
            for row in review['rows']:
                tr = page.get_by_role('row').filter(has=cell(row['stock_code']))
                expect(tr).to_contain_text(signed(row['intraday']))
                expect(tr).to_contain_text(signed(row['daily']))
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
            group.get_by_text('我的持仓',exact=True).click()
            editor = page.get_by_role('textbox',name=f'{day} 收盘持仓代码')
            if holdings_as_of(store, day):
                page.get_by_text('登记或修改持仓',exact=True).click()
            expect(editor).to_be_visible()
            editor.fill('；'.join(filter(None,[signal['top'][0]['stock_code'],outside,star,moved])))
            page.get_by_role('button',name='保存持仓').click()
            expect(cell(outside)).to_be_visible(timeout=15000)
            expect(page.get_by_role('row').filter(has=cell(star))).to_contain_text('权限范围外')
            if moved:
                expect(page.get_by_role('row').filter(has=cell(moved))).to_contain_text('刚跌出前四')
            pools.get_by_text(LABELS[FULL],exact=True).click()
            expect(page.get_by_role('row').filter(has=cell(star))).not_to_contain_text('权限范围外')
            pools.get_by_text(LABELS[MAIN],exact=True).click()
            expect(page.get_by_role('row').filter(has_text=outside)).to_contain_text('5')
            assert outside in holdings_as_of(store,day)['codes']
            choose(page, '榜单交易日', previous)
            expect(page.get_by_role('button',name='保存持仓')).to_have_count(0)
            group.get_by_text('今日前十',exact=True).click()
            expect(cell(review['rows'][0]['stock_code'])).to_be_visible()
            print(f'Chrome {width}px: scoped ranks, names, returns, holdings OK')
            page.close()
        browser.close()


if __name__ == '__main__':
    main(check)
