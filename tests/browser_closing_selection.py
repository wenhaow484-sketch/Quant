"""Opt-in real Chrome acceptance. The personal holdings editor uses a disposable workspace."""
from urllib.parse import parse_qs, urlencode, urlsplit
import re

from playwright.sync_api import expect, sync_playwright

from browser_record_names import main
from browser_research_lab import choose
from quant_core.closing_freshness import publication_freshness
from quant_core.closing_holdings import holdings_as_of
from quant_core.closing_update import latest as latest_quotes
from quant_core.closing_selection import latest, read_day, read_ranks
from quant_core.stock_pools import FULL, MAIN, LABELS
from quant_core.stock_names import names_for_display
from ui.rank_exit_history import index
from ui.closing_selection import signed


def check_commission_accounts(page, origin):
    registered = index()
    model = registered['related_fixed_account']['account']
    url = origin+'/?'+urlencode(dict(page='研究实验',view='model',result=model,panel='accounts'))
    expected = [('佣金万一','+4,554.58%','1,104,027.37'), ('佣金万三','+4,144.00%','3,088,666.96')]
    for (fee, _, _), rule in zip(expected,registered['commission_comparison'],strict=True):
        page.goto(url)
        expect(page.get_by_text('关联回测账户 · 7 个',exact=True)).to_be_visible(timeout=35000)
        page.get_by_role('button',name=re.compile('主板＋创业板 · 跌出前四卖出 · '+fee)).click()
        expect(page.get_by_role('heading',name='同一账户规则下的佣金对照')).to_be_visible(timeout=30000)
        assert parse_qs(urlsplit(page.url).query)['result']==['rank-exit/'+registered['accounts'][rule]['sha256']]
        for label,net,brokerage in expected:
            row = page.get_by_role('row').filter(has=page.get_by_role('cell',name=label,exact=True))
            expect(row).to_contain_text(net)
            expect(row).to_contain_text(brokerage)
        page.get_by_text('逐笔订单',exact=True).click()
        expect(page.get_by_text('成交假设与结果边界',exact=True)).to_be_visible()
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
    page.goto(url)
    page.get_by_role('button', name=re.compile('跌出前四卖出 · 一月和四月不开仓')).click()
    expect(page.get_by_role('heading', name='一月和四月不开仓的同条件对照')).to_be_visible()
    table = page.get_by_role('table').filter(has_text='全年允许开仓')
    expect(table.get_by_role('row').filter(has_text='全年允许开仓')).to_contain_text('+31.84%')
    expect(table.get_by_role('row').filter(has_text='一月和四月不开仓')).to_contain_text('+35.89%')
    page.get_by_text('每日持仓', exact=True).click()
    expect(page.get_by_role('radio', name='每日持仓', exact=True)).to_be_checked()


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
            current = publication_freshness(store.settings, latest_quotes(store.settings), latest(store.settings, MAIN))
            if current['editable_day'] == day:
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
            else:
                expect(editor).to_have_count(0)
                expect(page.get_by_role('button',name='保存持仓')).to_have_count(0)
            choose(page, '榜单交易日', previous)
            expect(page.get_by_role('button',name='保存持仓')).to_have_count(0)
            group.get_by_text('今日前十',exact=True).click()
            expect(cell(review['rows'][0]['stock_code'])).to_be_visible()
            check_commission_accounts(page, origin)
            print(f'Chrome {width}px: scoped ranks, names, returns, holdings, linked account and orders OK')
            page.close()
        browser.close()


if __name__ == '__main__':
    main(check)
