"""Opt-in real Chrome acceptance against the already running local read-only workbench."""

import argparse
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'src')]
from quant_core.config import load_settings
from ui.report_sources import Archive, QualityIndex, REASONS, account, current_finance_version


def finance_index(settings, require_finance_version=None):
    """Fail before Chrome starts if the requested final publication is unavailable."""
    version=current_finance_version()
    if require_finance_version is not None and version != require_finance_version:
        raise ValueError(f'Required finance {require_finance_version}; active publication is {version}')
    quality=QualityIndex(settings,version=version)
    assert not quality.issues, quality.issues
    if require_finance_version == 'v9':
        release=json.loads((ROOT/'config/ml_complete_release_v9.json').read_text(encoding='utf-8'))
        summary=json.loads((ROOT/'docs/ml_complete_v9_summary.json').read_text(encoding='utf-8'))
        if release.get('published') is not True or summary.get('stage') != 'complete' or summary.get('version') != 'ml_complete_v9':
            raise ValueError('V9 publication and accepted public verification summary are required')
        panel=quality.reader.json(release['panel'])
        if (panel['dependencies']['stage'] != 'complete' or summary['panel'] != release['panel']['sha256']
                or summary['baseline'] != release['baseline']['sha256'] or quality.digest != release['quality']['sha256']):
            raise ValueError('V9 panel, quality and public summary belong to different publications')
        cells=[row for row in summary['coverage'] if row['pool']=='price_volume']
        metrics={row['factor']:row for row in cells}
        if len(metrics) != len(cells):
            raise ValueError('Duplicate V9 public coverage metric')
        total,joint=quality.overview()
        if (total,joint) != (metrics['all_eight']['denominator'],metrics['all_eight']['after']):
            raise ValueError('V9 common coverage differs from accepted public summary')
        for factor in quality.items:
            if factor.source=='finance':
                row=next(row for row in quality.rows() if row['key']==factor.key)
                if (row['total'],row['valid']) != (metrics[factor.key]['denominator'],metrics[factor.key]['after']):
                    raise ValueError('V9 factor coverage differs from accepted public summary: '+factor.key)
    return version,quality


def run(port, screenshots, require_finance_version=None):
    version,quality=finance_index(load_settings(),require_finance_version)
    total,joint=quality.overview()
    jan_count=quality.cell('2022-01','parent_roe_ttm')['ok']
    jan_total=quality.parts['2022-01']['statistics']['total']
    archive = Archive(load_settings(), 'price_volume_v1')
    records, _, _, issues = account(archive, 'M0', 0)
    assert not issues
    holding_index = next(i for i, r in enumerate(records) if r['holdings'] and r['orders'])
    cash_index = next(i for i, r in enumerate(records) if not r['holdings'])
    origin = f'http://127.0.0.1:{port}'
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel='chrome', headless=True)
        for mobile in (False, True):
            width, height = (390, 844) if mobile else (1440, 940)
            context = browser.new_context(
                viewport=dict(width=width, height=height),
                has_touch=mobile,
                reduced_motion='reduce',
                device_scale_factor=1,
            )
            external, errors = [], []

            def local(route):
                host = urlsplit(route.request.url).hostname
                if host and host != '127.0.0.1':
                    external.append(host)
                    route.abort()
                else:
                    route.continue_()

            context.route('**/*', local)
            page = context.new_page()
            page.set_default_timeout(16000)
            page.on('pageerror', lambda error: errors.append(str(error)))

            def go(name):
                page.get_by_role('radiogroup').get_by_text(name, exact=True).click()
                expect(page.get_by_role('heading', name=name, exact=True)).to_be_visible()

            def select(name, value):
                box = page.get_by_role('combobox', name=name, exact=True)
                option = page.get_by_role('option', name=value, exact=True)
                from playwright.sync_api import TimeoutError as BrowserTimeout

                for attempt in range(3):
                    box.click()
                    try:
                        option.wait_for(timeout=3000)
                        break
                    except BrowserTimeout:
                        if attempt == 2:
                            raise
                option.click()

            def fit():
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1')

            def capture(name):
                if screenshots:
                    screenshots.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(screenshots / (name + ('-mobile' if mobile else '') + '.png')))

            page.goto(origin)
            expect(page.get_by_role('radio')).to_have_count(5)
            cells = page.locator('button[data-factor]')
            expect(cells).to_have_count(13 * 70)
            jan_roe=page.locator('button[data-factor="parent_roe_ttm"][data-month="2022-01"]')
            assert f'{jan_count:,} / {jan_total:,}' in jan_roe.get_attribute('aria-label')
            expect(page.get_by_text(f'{joint:,}', exact=True)).to_be_visible()
            expect(page.get_by_text(f'{total:,}', exact=True)).to_be_visible()
            jan = page.locator('button[data-factor="size"][data-month="2021-01"]')
            expect(jan).to_have_class('empty')
            assert '无合格样本' in jan.get_attribute('aria-label')
            fit()
            capture('quality')
            if mobile:
                scroll = page.locator('.scroller')
                before = page.locator('.heat tbody .label').first.bounding_box()['x']
                scroll.evaluate('(e)=>e.scrollLeft=e.scrollWidth')
                after = page.locator('.heat tbody .label').first.bounding_box()['x']
                assert abs(before - after) < 2 and scroll.evaluate('e=>e.scrollLeft') > 0
                cell = page.locator('button[data-factor="bp"][data-month="2026-10"]')
                cell.tap()
                expect(page.get_by_text('账面市值比 BP · 2026-10', exact=True).last).to_be_visible()
            else:
                jan.hover()
                expect(page.get_by_role('tooltip')).to_contain_text('无合格样本')
                cell = page.locator('button[data-factor="revenue_yoy"][data-month="2021-08"]')
                cell.hover()
                metric = quality.cell('2021-08', 'revenue_yoy')
                for reason in metric['why']:
                    expect(page.get_by_role('tooltip')).to_contain_text(REASONS.get(reason, reason))
                cell.click()
                expect(page.get_by_text('逐交易日覆盖', exact=True)).to_be_visible()
                for day in quality.days('2021-08', 'revenue_yoy'):
                    expect(page.get_by_text(day['day'], exact=True)).to_be_visible()
            go('因子库')
            cards = page.locator('.factor-card')
            expect(cards).to_have_count(13)
            expect(cards.filter(has=page.locator('.factor-meta', has_text='\u00b7 ' + version.upper()))).to_have_count(8)
            first, second = cards.nth(0).bounding_box(), cards.nth(1).bounding_box()
            assert (abs(first['y'] - second['y']) < 2) != mobile
            capture('factors')
            card = page.locator('article[data-factor="cash_profit"]')
            expect(card).to_contain_text('同期累计经营现金流 ÷ 同期累计合并净利润绝对值')
            card.locator('summary').click()
            expect(card.locator('dt').get_by_text('可用时点', exact=True)).to_be_visible()
            fit()
            go('模型研究')
            expect(page.locator('.report-table').get_by_text('有效配对', exact=True).first).to_be_visible()
            capture('models')
            select('研究因子', '账面市值比 BP')
            expect(page.get_by_text('V2 历史诊断', exact=True)).to_be_visible()
            expect(page.get_by_text(f'账面市值比 BP · {version.upper()} 尚无已发布的单因子评价。')).to_be_visible()
            select('实验档案', '静态与季度更新 · M0 / M1')
            expect(
                page.get_by_role('cell', name='M1_expanding_quarterly', exact=True).first
            ).to_be_visible()
            expect(page.get_by_text('此处是冻结量价档案。自行训练的算法在「我的模型」查看。')).to_be_visible()
            fit()
            go('历史回测')
            curve = page.locator('canvas.curve')
            expect(curve).to_be_visible()
            curve.scroll_into_view_if_needed()

            def point(i):
                b = curve.bounding_box()
                return b['x'] + 50 + i * (b['width'] - 65) / (len(records) - 1), b['y'] + b['height'] * 0.48

            def choose(i):
                # On narrow screens multiple trading days can share one physical pixel.
                # Use the accessible precision control to identify a day after tapping the plot.
                if mobile:
                    page.touchscreen.tap(*point(i))
                    curve.focus()
                    page.keyboard.press('Home')
                    for _ in range(i):
                        page.keyboard.press('ArrowRight')
                    page.keyboard.press('Enter')
                else:
                    page.mouse.click(*point(i))
                expect(curve).to_have_attribute('data-date', records[i]['date'])

            held = records[holding_index]
            cash = records[cash_index]
            if not mobile:
                page.mouse.move(*point(holding_index))
                tip = page.get_by_role('tooltip')
                expect(tip).to_contain_text(held['holdings'][0]['code'])
                expect(tip).to_contain_text(f"{held['holdings'][0]['weight']:.2%}")
            choose(holding_index)
            book = page.locator('.book')
            expect(book).to_contain_text(f"{held['cash']:,.2f}")
            expect(book).to_contain_text(f"{held['holdings'][0]['value']:,.2f}")
            expect(book).to_contain_text(f"{held['orders'][0]['gross']:,.2f}")
            choose(cash_index)
            expect(book).to_contain_text('当日空仓')
            expect(book).to_contain_text(f"{cash['equity']:,.2f}")
            # Wait for the new legend before checking that the selected account date survived.
            for index_name in ('中证500', '中证1000', '关闭', '沪深300'):
                select('价格指数基准', index_name)
                if index_name == '关闭':
                    expect(page.locator('.chart-key')).to_have_count(1)
                else:
                    expect(page.locator('.chart-key').last).to_contain_text(index_name)
                expect(curve).to_have_attribute('data-date', cash['date'])
                expect(book).to_contain_text(f"{cash['cash']:,.2f}")
            if not mobile:
                curve.scroll_into_view_if_needed()
                full_scores = page.locator('.report-stats').inner_text()
                page.mouse.move(*point(40))
                page.mouse.down()
                page.mouse.move(*point(100), steps=6)
                page.mouse.up()
                expect(curve).to_have_attribute('data-left','40')
                assert page.locator('.report-stats').inner_text() == full_scores
                curve.dblclick()
                expect(curve).to_have_attribute('data-left','0')
                select('相位', '1')
                expect(curve).to_have_attribute('data-account', archive.cells['M0'][2] + ':M0:base:1')
                select('模型账户', 'M1')
                expect(curve).to_have_attribute('data-account', archive.cells['M1'][2] + ':M1:base:1')
                exp = page.get_by_text('查看全部 21 个相位', exact=True)
                exp.click()
                expect(page.get_by_role('cell', name='20', exact=True).last).to_be_visible()
            fit()
            page.locator('[data-testid="stMain"]').evaluate('e=>e.scrollTop=0')
            capture('account')
            page.reload()
            expect(page.locator('button[data-factor]')).to_have_count(910)
            assert not errors, errors
            assert not external, external
            print(
                ('mobile' if mobile else 'desktop')
                + ' four views, coverage, account and index interactions passed'
            )
            context.close()
        browser.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', default=8501, type=int, choices=range(1, 65536), metavar='PORT')
    parser.add_argument('--screenshots', type=Path)
    parser.add_argument('--require-finance-version', choices=('v9',),
                        help='Refuse fallback and reconcile V9 with its accepted public summary before Chrome starts')
    args = parser.parse_args()
    run(args.port, args.screenshots, args.require_finance_version)
