"""Chrome acceptance for the study, version and account drill-down on a private catalog copy."""
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import expect, sync_playwright

from browser_record_names import main
from browser_research_lab import choose
from ui.lab_results import LabArchive
from ui.report_layout import pct
from ui.study_catalog import Catalog


def check(origin, store):
    catalog = Catalog(store)
    before = {k:(r['state'], r['published']) for k,r in catalog.runs.items()}
    study, mid, links = next(
        (s, m, keys) for s, models in catalog.by_study.items() for m, keys in models.items()
        if catalog.models[m]['owner'] == s and catalog.models[m]['prediction'].get('algorithm')=='XGBoost'
    )
    link = links[0]
    labels = catalog.account_labels(study, mid)
    version = catalog.models[mid]['name']
    item = catalog.accounts[link]['item']
    phases = LabArchive(store.settings,item).phases(item['account']['model']).set_index('phase')
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel='chrome', headless=True)
        page = browser.new_page(viewport={'width':1440,'height':980})
        page.set_default_timeout(60000)
        page.goto(origin+'/?'+urlencode({'page':'模型研究','result':link}))
        expect(page.get_by_role('heading',name=version,exact=True,level=1)).to_be_visible()
        group = page.get_by_role('radiogroup',name='训练版本视图')
        group.get_by_text('预测表现',exact=True).click()
        expect(page.locator('[data-testid="stDataFrame"]').first).to_be_visible()
        expect(page.locator('.study-facts')).to_have_count(0)
        expect(page.get_by_text('评分因子',exact=True)).to_have_count(0)
        group.get_by_text('版本配置',exact=True).click()
        expect(page.get_by_text('评分因子',exact=True)).to_be_visible()
        expect(page.get_by_text('训练区间',exact=True)).to_be_visible()
        expect(page.get_by_text('验证区间',exact=True)).to_be_visible()
        expect(page.locator('.study-facts').first).to_contain_text('训练标签')
        expect(page.locator('.study-facts').first).to_contain_text('评分因子数')
        page.get_by_role('button',name='改名',exact=True).click()
        page.get_by_role('dialog').get_by_role('button',name='取消').click()
        group.get_by_text('关联账户',exact=True).click()
        page.get_by_role('button',name=labels[link],exact=True).click()
        expect(page.locator('canvas.curve')).to_be_visible()
        assert parse_qs(urlsplit(page.url).query)['result']==[link]
        for phase in dict.fromkeys([phases.index[0],phases.index[-1]]):
            choose(page,'调仓起点',str(phase))
            expect(page.locator('.report-stats div').filter(has_text=f'起点 {phase} · 扣费后累计收益')).to_contain_text(pct(phases.loc[phase,'total_return']))
            expect(page.locator('.report-stats div').filter(has_text='全部起点 · 扣费收益中位数')).to_contain_text(pct(phases.total_return.median()))
            expect(page.locator('.chart-key').first).to_contain_text(f'起点 {phase}')
        metrics=page.get_by_text('账户评价、参数与费用',exact=True)
        if not metrics.evaluate("e=>e.closest('details').open"):
            metrics.click()
        expect(page.get_by_role('columnheader',name='交易费用（元）')).to_be_visible()
        page.get_by_role('button',name=version,exact=True).click()
        expect(group.get_by_role('radio',name='关联账户',exact=True)).to_be_checked()
        page.get_by_role('button',name='实验目录',exact=True).click()
        page.get_by_text('历史档案',exact=True).click()
        expect(page.get_by_role('heading',name='冻结研究档案')).to_be_visible()
        expect(page.get_by_text('历史研究专题',exact=True)).to_be_visible()
        page.get_by_text('历史研究专题',exact=True).click()
        expect(page.get_by_role('heading',name='历史行情因子诊断')).to_be_visible()
        expect(page.get_by_text('财务因子增量实验',exact=True)).to_be_visible()
        page.goto(origin+'/?'+urlencode({'page':'模型研究','result':'frozen/price_volume_v1/M0'}))
        expect(page.get_by_role('heading',name='M0',level=1,exact=True)).to_be_visible()
        group.get_by_text('版本配置',exact=True).click()
        expect(page.get_by_text('评分因子',exact=True)).to_be_visible()
        page.goto(origin+'/?'+urlencode({'page':'历史回测','result':'frozen/price_volume_v1/M0'}))
        expect(page.locator('canvas.curve')).to_be_visible()
        assert parse_qs(urlsplit(page.url).query)['view']==['account']
        draft = next(r for r in catalog.runs.values() if r['state']=='draft')
        page.goto(origin+'/?'+urlencode({'page':'研究实验','experiment':draft['id']}))
        expect(page.get_by_role('heading',name=draft['name'],level=2,exact=True)).to_be_visible()
        expect(page.get_by_role('button',name='运行此草稿')).to_be_visible()
        page.get_by_role('button',name='复制运行配置').click()
        name = page.get_by_role('textbox',name='运行名称',exact=True)
        expect(name).to_have_value(draft['name'][:95]+' · 副本')
        name.fill('浏览器临时副本 · 恢复编辑')
        name.press('Enter')
        page.get_by_text('实验概览',exact=True).click()
        page.get_by_text('配置运行',exact=True).click()
        expect(name).to_have_value('浏览器临时副本 · 恢复编辑')
        assert parse_qs(urlsplit(page.url).query)['study']==[draft['study_id']]
        page.reload()
        expect(name).to_have_value('浏览器临时副本 · 恢复编辑')
        assert store.get(draft['id'])['state']=='draft'
        assert not page.locator('[data-testid="stException"]').count()
        browser.close()
    assert before == {r['id']:(r['state'],r['published']) for r in store.list()}
    print(f'Verified study panels, management, ledger of {len(phases)} offsets, archive links and restored draft.')


if __name__=='__main__':
    main(check)
