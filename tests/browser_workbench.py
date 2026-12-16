"""Opt-in local Chrome acceptance. Pass --isolated to protect personal preferences."""

import argparse
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlencode, urlsplit

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'src')]
from quant_core.config import load_settings, workbench_dir
from quant_core.stock_names import annotate,names_for_display
from quant_core.workbench_factors import RECOVERY_VERSION, finance_label
from quant_core.workbench.reports import Archive, QualityIndex, REASONS, account, current_finance_version


def finance_index(settings, require_finance_version=None):
    """Fail before Chrome starts if the requested final publication is unavailable."""
    version=current_finance_version()
    if require_finance_version is not None and version != require_finance_version:
        raise ValueError(f'Required finance {require_finance_version}; active publication is {version}')
    quality=QualityIndex(settings,version=version)
    assert not quality.issues, quality.issues
    if require_finance_version == RECOVERY_VERSION:
        summary=json.loads((ROOT/'docs/target_recovery_summary.json').read_text(encoding='utf-8'))
        expected={r['factor']:r for r in summary['coverage'] if r['pool']=='price_volume'}
        total,joint=quality.overview()
        if summary['version'] != version or quality.changes != expected or joint != expected['all_eight']['after']:
            raise ValueError('补缺结果与工作台版本或交集不一致')
        for row in quality.rows():
            if row['key'] in expected and (row['total'],row['valid']) != (total,expected[row['key']]['after']):
                raise ValueError('因子卡片与发布结果不一致')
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
    names = names_for_display(archive.reader.settings)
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
                nav = page.get_by_role('radiogroup', name='工作台导航')
                nav.get_by_text(name, exact=True).click()
                expect(nav.get_by_role('radio',name=name,exact=True)).to_be_checked()

            def select(name, value):
                from browser_research_lab import choose as choose_option
                choose_option(page,name,value)

            def fit():
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1')

            def capture(name):
                if screenshots:
                    screenshots.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(screenshots / (name + ('-mobile' if mobile else '') + '.png')))

            page.goto(origin+'/?'+urlencode({'page':'数据质量'}))
            select('质量视图','财务与估值')
            expect(page.get_by_role('radiogroup', name='工作台导航').get_by_role('radio')).to_have_count(4)
            select('时间轴年份','全部历史')
            cells = page.locator('button[data-factor]')
            expect(cells).to_have_count(13 * 70)
            jan_roe=page.locator('button[data-factor="parent_roe_ttm"][data-month="2022-01"]')
            assert f'{jan_count:,} / {jan_total:,}' in jan_roe.get_attribute('aria-label')
            page.get_by_text('版本与口径',exact=True).click()
            expect(page.get_by_text(f'八项均有效 {joint:,} 个证券日 / 量价合格 {total:,} 个证券日。')).to_be_visible()
            page.get_by_text('版本与口径',exact=True).click()
            jan = page.locator('button[data-factor="size"][data-month="2021-01"]')
            expect(jan).to_have_class('empty')
            assert '无合格样本' in jan.get_attribute('aria-label')
            fit()
            capture('quality')
            if mobile:
                page.get_by_label('查看因子月份').select_option('bp')
                expect(page.locator('.scroller')).to_be_hidden()
                cell = page.locator('button[data-pick-month="2026-10"]')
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
            go('因子研究')
            select('因子库视图','财务与冻结因子目录')
            expect(page.get_by_text('量价合格池覆盖', exact=False)).to_be_visible()
            catalog=page.locator('summary').filter(has_text=f'全部因子 · {len(quality.items)}')
            catalog.click()
            table=page.locator('.report-table')
            expect(table.get_by_role('row')).to_have_count(1+len(quality.items))
            expect(table.get_by_role('row').filter(has_text=finance_label(version))).to_have_count(8)
            for item in quality.items:
                expect(table.get_by_role('cell', name=item.name,exact=True)).to_be_visible()
            catalog.click()
            def show_factor(key):
                factor = next(f for f in quality.items if f.key == key)
                select('查找财务或冻结因子', factor.group+' · '+factor.name)
                expect(page.locator('[data-testid=stCode]')).to_contain_text(factor.formula)
                detail = page.locator('summary').filter(has_text='组成与使用条件')
                if not detail.evaluate("e=>e.closest('details').open"):
                    detail.click()
                expect(page.get_by_text('可用时点',exact=True)).to_be_visible()

            if version == RECOVERY_VERSION:
                show_factor('bp')
                expect(page.get_by_text('本轮补缺', exact=True)).to_be_visible()
                expect(page.get_by_text(f"新增 {quality.changes['bp']['added']:,}",exact=False)).to_be_visible()
                expect(page.get_by_text('永续债', exact=False).first).to_be_visible()
            show_factor('cash_profit')
            expect(page.locator('[data-testid=stCode]')).to_contain_text('同期累计经营现金流 ÷ 同期累计合并净利润绝对值')
            fit()
            capture('factors')
            go('实验与回测')
            select('实验区视图','实验')
            directory=page.get_by_role('button',name=re.compile('^(返回)?实验目录$'))
            history=page.get_by_text('历史档案',exact=True)
            directory.or_(history).first.wait_for()
            if directory.is_visible():
                directory.click()
            history.click()
            topics=page.locator('summary').filter(has_text='历史研究专题')
            if not topics.evaluate("e=>e.closest('details').open"):
                topics.click()
            summary=page.locator('summary').filter(has_text='单因子评价与冻结多模型对照')
            summary.wait_for()
            if not summary.evaluate("e=>e.closest('details').open"):
                summary.click()
            expect(page.get_by_role('combobox',name='研究因子',exact=True)).to_be_visible()
            expect(page.locator('.report-table').get_by_text('有效配对', exact=True).first).to_be_visible()
            capture('models')
            select('研究因子', '账面市值比 BP')
            expect(page.get_by_text('V2 历史诊断', exact=True)).to_be_visible()
            expect(page.get_by_text(f'账面市值比 BP · {finance_label(version)} 尚无已发布的单因子评价。')).to_be_visible()
            select('实验档案', '静态与季度更新 · M0 / M1')
            expect(
                page.get_by_role('cell', name='M1_expanding_quarterly', exact=True).first
            ).to_be_visible()
            expect(page.get_by_text('参照档案中的模型共用同一批证券日。')).to_be_visible()
            fit()
            page.goto(origin+'/?'+urlencode({'page':'历史回测','result':'frozen/price_volume_v1/M0'}))
            select('调仓起点','0')
            select('价格指数基准','沪深300')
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
                expect(tip).to_contain_text(annotate(held['holdings'][0]['code'],names))
                expect(tip).to_contain_text(f"{held['holdings'][0]['weight']:.2%}")
            choose(holding_index)
            book = page.locator('.book')
            expect(book).to_contain_text(annotate(held['orders'][0]['code'],names))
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
                select('调仓起点', '1')
                expect(curve).to_have_attribute('data-account', archive.cells['M0'][2] + ':M0:base:1')
                page.goto(origin+'/?'+urlencode({'page':'历史回测','result':'frozen/price_volume_v1/M1'}))
                expect(curve).to_have_attribute('data-account',re.compile('^'+archive.cells['M1'][2]+':M1:base:'))
                select('调仓起点','1')
                expect(curve).to_have_attribute('data-account', archive.cells['M1'][2] + ':M1:base:1')
                exp = page.get_by_text('查看全部 21 个调仓起点', exact=True)
                if not exp.evaluate("e=>e.closest('details').open"):
                    exp.click()
                expect(page.get_by_role('cell', name='20', exact=True).last).to_be_visible()
            fit()
            page.locator('[data-testid="stMain"]').evaluate('e=>e.scrollTop=0')
            capture('account')
            page.reload()
            expect(page.locator('canvas.curve')).to_be_visible()
            go('因子研究')
            expect(page.get_by_text('可用时点',exact=True)).to_be_visible()
            expect(page.locator('[data-testid=stCode]')).to_contain_text('同期累计经营现金流')
            select('质量视图','财务与估值')
            expect(page.get_by_text('逐交易日覆盖',exact=True)).to_be_visible()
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
    parser.add_argument('--isolated', action='store_true', help='Use a disposable copy of the local preferences')
    parser.add_argument('--screenshots', type=Path)
    parser.add_argument('--require-finance-version', choices=('v9',RECOVERY_VERSION),
                        help='Require the selected financial publication and reconcile its public coverage')
    args = parser.parse_args()
    if args.isolated:
        from browser_record_names import main

        def check(origin, store):
            # Job metadata is in SQLite, but its verified diagnostic results are local sidecars.
            original = workbench_dir() / "diagnostics"
            for report in original.glob("*/report.json"):
                if not re.fullmatch("[0-9a-f]{32}", report.parent.name):
                    continue
                dest = store.workspace/"diagnostics"/report.parent.name
                dest.mkdir(parents=True)
                for name in ("report.json", "daily.parquet", "yearly.parquet", "strata.parquet"):
                    path = report.parent/name
                    if path.is_file() and path.resolve() == path:
                        (dest/name).write_bytes(path.read_bytes())
            run(urlsplit(origin).port, args.screenshots, args.require_finance_version)
        main(check)
    else:
        run(args.port, args.screenshots, args.require_finance_version)
