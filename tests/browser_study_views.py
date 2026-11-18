"""Opt-in navigation regression on two published models from the same real study."""
import argparse
from pathlib import Path
from urllib.parse import urlencode

from playwright.sync_api import expect, sync_playwright

from browser_research_lab import LabStore, choose, load_settings
from ui.lab_results import LabArchive
from ui.report_sources import account
from ui.study_catalog import Catalog


def open_page(page, origin, title, link):
    page.goto(origin + '/?' + urlencode({'page':title, 'result':link}))
    expect(page.get_by_role('heading', name=title, exact=True)).to_be_visible()


def go(page, title):
    page.locator('.st-key-workbench_page').get_by_text(title, exact=True).click()
    expect(page.get_by_role('heading', name=title, exact=True)).to_be_visible()


def run(port, run_id, other_id, screenshots=None):
    catalog = Catalog(LabStore(load_settings()))
    links = [k for k,a in catalog.accounts.items() if a['run'] == run_id]
    link = next(k for k in links if catalog.accounts[k]['item']['spec']['positions'] == 8)
    other = next(k for k,a in catalog.accounts.items() if a['run'] == other_id and a['item']['spec']['positions'] == 8)
    first,second = catalog.accounts[link],catalog.accounts[other]
    study,mid = first['study'],first['model']
    assert study == second['study'] and mid != second['model']
    labels = catalog.account_labels(study,mid)
    models = catalog.model_entries(study)
    item = first['item']
    phase = 2
    records,_,_,issues = account(LabArchive(load_settings(),item),item['account']['model'],phase)
    assert not issues
    traded = next(r for r in records if r['holdings'] and r['orders'])
    target = next((r for r in records if r['date']=='2025-01-07'),traded)
    origin = f'http://127.0.0.1:{port}'
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel='chrome', headless=True)
        for mobile in (False,True):
            size = dict(width=390 if mobile else 1440,height=844 if mobile else 980)
            context = browser.new_context(viewport=size,reduced_motion='reduce')
            page = context.new_page()
            errors = []
            page.on('pageerror',lambda exc: errors.append(str(exc)))
            page.set_default_timeout(25000)
            open_page(page,origin,'模型研究',other)
            model_box = page.locator('.st-key-page_2').get_by_role('combobox',name='训练版本',exact=True)
            expect(model_box).to_have_value(models[second['model']])
            score_month = page.get_by_role('combobox',name='预测月份',exact=True)
            summary=page.locator('summary').filter(has_text='逐日预测分数')
            summary.wait_for()
            if not summary.evaluate("e=>e.closest('details').open"):
                summary.click()
            expect(score_month).to_be_visible()
            month = target['date'][:7]
            choose(page,'预测月份',month)
            choose(page,'信号日',target['date'])
            open_page(page,origin,'历史回测',link)
            account_box = page.get_by_role('combobox',name='模型账户',exact=True)
            expect(account_box).to_have_value(labels[link])
            account_box.click()
            expect(page.get_by_role('option')).to_have_count(len(labels))
            account_box.press('Escape')
            choose(page,'相位',str(phase))
            choose(page,'价格指数基准','中证500')
            curve = page.locator('canvas.curve')
            expect(curve).to_have_attribute('data-account',item['account']['outputs']['nav']['sha256']+':'+item['account']['model']+':base:2')
            if curve.get_attribute('data-right')!=str(len(records)-1) or curve.get_attribute('data-left')!='0':
                curve.dblclick()
                expect(curve).to_have_attribute('data-right',str(len(records)-1))
            for record in (traded,target):
                curve.focus()
                curve.press('Home')
                for _ in range(records.index(record)):
                    curve.press('ArrowRight')
                curve.press('Enter')
                expect(curve).to_have_attribute('data-date',record['date'])
                expect(page.locator('.book')).to_contain_text(f"{record['cash']:,.2f}")
                if record['orders']:
                    expect(page.locator('.book')).to_contain_text(record['orders'][0]['code'])
                page.wait_for_timeout(500)
            # Drag far enough to exercise the saved zoom independently of the pinned day.
            page.wait_for_timeout(650)
            curve.scroll_into_view_if_needed()
            box = curve.bounding_box()
            def coord(index):
                return box['x']+50+index*(box['width']-65)/(len(records)-1),box['y']+box['height']*.45
            page.mouse.move(*coord(0))
            page.mouse.down()
            page.mouse.move(*coord(55),steps=6)
            page.mouse.up()
            expect(curve).not_to_have_attribute('data-right',str(len(records)-1))
            span = curve.get_attribute('data-right')
            go(page,'模型研究')
            expect(model_box).to_have_value(models[second['model']])
            expect(score_month).to_have_value(month)
            expect(page.get_by_role('combobox',name='信号日',exact=True)).to_have_value(target['date'])
            go(page,'历史回测')
            for reload in (False,True):
                if reload:
                    page.reload()
                expect(account_box).to_have_value(labels[link])
                expect(page.locator('.st-key-account_controls').get_by_role('combobox',name='训练版本',exact=True)).to_have_value(models[mid])
                expect(page.get_by_role('combobox',name='相位',exact=True)).to_have_value(str(phase))
                expect(page.get_by_role('combobox',name='价格指数基准')).to_have_value('中证500')
                expect(curve).to_have_attribute('data-date',target['date'])
                expect(curve).to_have_attribute('data-right',span)
                expect(page.locator('.book')).to_contain_text(f"{target['equity']:,.2f}")
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
            if screenshots:
                screenshots.mkdir(parents=True,exist_ok=True)
                page.locator('[data-testid=stMain]').evaluate('e=>e.scrollTop=0')
                page.screenshot(path=str(screenshots/('ledger-mobile.png' if mobile else 'ledger-desktop.png')))
            context.close()
            context = browser.new_context(viewport=size)
            # A restored tab with an old deep link must not reset the global last active page.
            passive=context.new_page()
            open_page(passive,origin,'模型研究',other)
            expect(passive.get_by_role('combobox',name='训练版本',exact=True)).to_have_value(models[second['model']])
            passive.close()
            page = context.new_page()
            page.goto(origin)
            expect(page.get_by_role('heading',name='历史回测',exact=True)).to_be_visible()
            expect(page.locator('canvas.curve')).to_have_attribute('data-date',target['date'])
            expect(page.locator('canvas.curve')).to_have_attribute('data-right',span)
            assert not errors,errors
            context.close()
            print('mobile' if mobile else 'desktop', 'models, accounts, benchmark, phase, pinned ledger and zoom restored',target['date'],flush=True)
        browser.close()


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port',type=int,required=True)
    parser.add_argument('--training-run',required=True)
    parser.add_argument('--peer-run',required=True)
    parser.add_argument('--screenshots',type=Path)
    args=parser.parse_args()
    run(args.port,args.training_run,args.peer_run,args.screenshots)
