"""Exercise published factor, study and quality views with Chrome and private preferences."""
import argparse
from pathlib import Path
import re
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import expect, sync_playwright

from browser_record_names import main
from browser_research_lab import choose
from quant_core.factor_mining import release
from quant_core.published_experiments import PublicationReader
from ui.lab_methods import TARGET_LABELS
from ui.lab_results import LabArchive
from ui.mining_library import published_comparison
from ui.study_catalog import Catalog


def url(origin, **params):
    return origin + '/?' + urlencode(params)


def radio(page, group, label):
    page.get_by_role('radiogroup', name=group, exact=True).get_by_text(label, exact=True).click()


def factor_flow(page, rec, capture):
    table = page.locator('table.factor-compare')
    rows = table.locator('tbody tr')
    selectors = page.get_by_role('combobox', name='准入状态')
    admitted = rec['admitted']
    expect(selectors).to_have_value(f'已入库 {len(admitted)}', timeout=30000)
    page.get_by_role("button", name="显示指标").click()
    page.get_by_role("button", name="全部展开").click()
    expect(rows).to_have_count(len(admitted))
    start, end = (date[:4] for date in rec['protocol']['confirm'])
    expect(table).to_have_attribute('aria-label', re.compile(f'确认期.*{start}.*{end}' if start != end else f'确认期.*{start}'))
    values = [rec['factors'][key]['confirm'] for key in rows.evaluate_all(
        '(rows) => rows.map(row => row.dataset.factor)')]
    floors = [min(v['ic'], v['rank_ic']) for v in values]
    assert floors == sorted(floors, reverse=True)
    capture('factor-library')

    # Sort, open two different rows and return to the same order and scroll position.
    table.get_by_role('button', name='确认期 RankIC').click()
    expected = rows.evaluate_all('(rows) => rows.map(row => row.dataset.factor)')
    for index in (0, len(expected) - 1):
        row = rows.nth(index)
        button = row.get_by_role('button')
        button.scroll_into_view_if_needed()
        list_top = table.evaluate('table => table.parentElement.scrollTop')
        main_top = page.locator('[data-testid="stMain"]').evaluate('e => e.scrollTop')
        name = rec['factors'][expected[index]]['name']
        button.click()
        expect(page.locator('.factor-focus h3')).to_have_text(name)
        expect(page.locator('table.evidence-table')).to_have_count(1)
        expect(page.get_by_text("60 个交易日滚动均值",exact=True)).to_have_count(0)
        page.get_by_text("计算方法与研究假设",exact=True).click()
        explanation = page.get_by_role('region', name='因子说明')
        expect(explanation.locator('code')).to_have_text(rec['factors'][expected[index]]['expression'])
        expect(explanation.get_by_text('理论依据与研究假设', exact=True)).to_be_visible()
        page.get_by_text("预测期限对照 · ",exact=False).click()
        periods = page.locator('table.evidence-table').nth(1)
        expect(periods.locator('tbody tr')).to_have_count(len(rec['protocol']['horizons']))
        expect(periods.locator('tr.chosen')).to_contain_text('锁定')
        page.get_by_text("稳定性与逐日样本",exact=True).click()
        expect(page.get_by_text('60 个交易日滚动均值', exact=True)).to_be_visible()
        if index == 0:
            capture('factor-evidence')
            radio(page, '证据区间', re.compile('^筛选 ·'))
            choose(page, '收益期限', '2 日')
            expect(page.get_by_text('筛选期 · 2 日收益 ·', exact=False)).to_be_visible()
        page.get_by_role('button', name='返回因子比较').click()
        expect(table.locator('th[aria-sort="descending"]')).to_contain_text('RankIC')
        assert expected == rows.evaluate_all('(rows) => rows.map(row => row.dataset.factor)')
        expect(button).to_be_focused()
        assert abs(table.evaluate('e => e.parentElement.scrollTop') - list_top) <= 3
        assert abs(page.locator('[data-testid="stMain"]').evaluate('e => e.scrollTop') - main_top) <= 3
    choose(page, "准入状态", f'全部 {len(rec["factors"])}')
    page.get_by_role("button", name="全部展开").click()
    expect(rows).to_have_count(len(rec['factors']))
    search = page.get_by_role('textbox', name='查找因子')
    search.fill('不存在的因子名称')
    search.press('Enter')
    expect(page.get_by_text('没有匹配的因子。', exact=False)).to_be_visible()
    search.fill('')
    search.press('Enter')
    expect(search).to_have_value('')
    page.get_by_role('button', name='全部展开').click()
    expect(rows).to_have_count(len(rec['factors']), timeout=30000)
    choose(page, "准入状态", f"已入库 {len(admitted)}")
    page.set_viewport_size({'width':390, 'height':844})
    expect(table).to_be_visible()
    assert table.evaluate('e => e.getBoundingClientRect().width <= innerWidth')
    capture('factor-mobile')
    page.set_viewport_size({'width':1440, 'height':980})
    page.get_by_text('同期限账户', exact=True).click()
    page.get_by_role('button', name='打开本次研究实验').click()


def study_flow(page, origin, store, study, capture):
    catalog = Catalog(store)
    name = catalog.studies[study]['name']
    expect(page.get_by_role('heading', name=name, exact=True).first).to_be_visible()
    assert parse_qs(urlsplit(page.url).query)['study'] == [study]
    page.get_by_role('button', name='返回实验目录').click()
    radio(page, '实验目录', '我的实验')
    page.get_by_role('button', name='筛选').click()
    choose(page, '实验活动日期', sorted(catalog.event_dates(study))[-1])
    page.keyboard.press('Escape')
    search = page.get_by_role('textbox', name='查找实验')
    search.fill(name)
    search.press('Enter')
    page.get_by_role('button', name=name, exact=True).click()
    mid = next(mid for mid in catalog.by_study[study]
               if catalog.models[mid]['prediction']['algorithm'] == 'XGBoost')
    version = catalog.models[mid]['name']
    labels = catalog.account_labels(study, mid)
    link = next(k for k in labels if catalog.accounts[k]['item']['spec']['positions'] == 4)
    item = catalog.accounts[link]['item']
    row = page.locator('[class*="st-key-model_row_"]').filter(has_text=version).first
    row.get_by_role('button', name='个回测账户').click()
    expect(page.locator('.report-header h1')).to_have_text(version)
    pred = catalog.models[mid]['prediction']
    transform = pred.get('preprocessing', {}).get('target_transform', 'raw')
    capture('training-version')
    radio(page, '训练版本视图', '版本配置')
    expect(page.locator('.study-facts').first).to_contain_text(TARGET_LABELS[transform])
    expect(page.locator('.factor-names li')).to_have_count(len(pred.get('score_factors', pred['factors'])))
    radio(page, '训练版本视图', '关联账户')
    page.get_by_role('button', name=labels[link], exact=True).click()
    curve = page.locator('canvas.curve')
    archive = LabArchive(store.settings, item)
    phase_data = archive.phases(item['account']['model']).set_index('phase')
    stats = page.locator('.report-stats').first
    for phase in (0, 1):
        choose(page, '调仓起点', str(phase))
        expect(curve).to_have_attribute('data-account', re.compile(f':base:{phase}$'), timeout=90000)
        expect(stats).to_contain_text(f"{phase_data.loc[phase, 'total_return']:.2%}")
        expect(stats).to_contain_text(f"{phase_data.loc[phase, 'max_drawdown']:.2%}")
        expect(stats).to_contain_text(f'{phase_data.total_return.median():.2%}')
        if phase == 0:
            capture('backtest-account')
    print(f'Account phases={len(phase_data)}, phase 0={phase_data.loc[0, "total_return"]:.2%}, '
          f'median={phase_data.total_return.median():.2%}', flush=True)
    for legacy, view in [('模型研究', 'model'), ('历史回测', 'account')]:
        page.goto(url(origin, page=legacy, result=link))
        if view == 'account':
            expect(curve).to_be_visible(timeout=90000)
        else:
            expect(page.locator('.report-header h1')).to_have_text(version)
        assert parse_qs(urlsplit(page.url).query)['view'] == [view]


def quality_flow(page, capture):
    page.locator('.st-key-workbench_page').get_by_text('数据与运维', exact=True).click()
    choose(page, '质量视图', '历史行情因子')
    expect(page.get_by_role('heading', name='行情因子覆盖时间轴')).to_be_visible()
    cell = page.locator('button[data-factor="mom_20"]').first
    expect(cell).to_be_visible(timeout=90000)
    capture('market-quality')
    choose(page, '时间轴年份', '2019')
    page.set_viewport_size({'width':390, 'height':844})
    page.locator('[aria-label="查看因子月份"]').select_option('mom_20')
    page.locator('button[data-pick-month="2019-07"]').click()
    heading = page.get_by_role('heading', name='20日动量 · 2019-07')
    expect(heading).to_be_visible(timeout=90000)
    expect(page.get_by_text('池内缺失原因', exact=False).first).to_be_visible()
    expect(page.get_by_role('combobox', name='行情交易日')).to_be_visible()
    heading.scroll_into_view_if_needed()
    capture('month-mobile')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 2')
    choose(page, '质量视图', '财务与估值')
    expect(page.get_by_role('heading', name='财务与估值覆盖')).to_be_visible(timeout=60000)


def check(origin, store, screenshots):
    ref, rec = release(store.settings)
    compared = published_comparison(store.settings, PublicationReader(store.settings), rec, ref)
    # Exercise first-open defaults even when the copied workspace has a saved comparison.
    store.save_view('mining_compare/' + ref['sha256'], {'stage': None, 'category': None, 'query': ''})
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel='chrome', headless=True)
        page = browser.new_page(viewport={'width':1440, 'height':980}, reduced_motion='reduce')
        expect.set_options(timeout=20000)
        page.set_default_timeout(30000)
        errors = []
        page.on('pageerror', lambda e: errors.append(str(e)))

        def capture(name):
            if screenshots:
                screenshots.mkdir(parents=True, exist_ok=True)
                expect(page.locator('[data-stale="true"]')).to_have_count(0, timeout=90000)
                page.screenshot(path=str(screenshots / (name + '.png')))

        page.goto(url(origin, page='因子库', view='admission'))
        expect(page.locator('.st-key-workbench_page [data-testid="stRadioOption"] p')).to_have_text(
            ['今日决策', '因子研究', '实验与回测', '数据与运维'])
        factor_flow(page, rec, capture)
        study_flow(page, origin, store, compared['study'], capture)
        quality_flow(page, capture)
        expect(page.locator('[data-testid="stException"]')).to_have_count(0)
        assert not errors, errors
        browser.close()
    print('Verified factor comparison and return, experiment, account, bookmarks, desktop and mobile quality.', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--screenshots', type=Path)
    args = parser.parse_args()
    main(lambda origin, store: check(origin, store, args.screenshots))
